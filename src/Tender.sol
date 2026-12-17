// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Escrow} from "./Escrow.sol";
import {IBidderRegistry} from "./BidderRegistry.sol";

/// @title Tender
/// @notice 单个招标项目。管状态机（谁能做什么、什么时候能做）与判定规则（谁中标、哪期该放款），
///         资金一律交给配套的 Escrow 保管，本合约不直接持有任何余额。
///
/// 三条时间约束：
/// - 公告期内招标方可以单方撤销；一旦进入揭示期，撤销必须监管批准 + 补偿已揭示的投标人
/// - 定标后招标方超过 FUND_WINDOW 不存项目款，任何人可解约，履约保证金退回中标方
/// - 中标方提交交付物后招标方超过 ACCEPT_WINDOW 不验收，视为通过，中标方可自行提款
contract Tender {
    // ---------- 类型 ----------
    enum State {
        DRAFT, // 草稿（构造中，外部不可观测）
        BIDDING, // 公告中，接受承诺与保证金
        REVEALING, // 揭示中，接受开标
        AWARDED, // 已定标，等待招标方存入项目款
        PERFORMING, // 履约中，按里程碑验收放款
        COMPLETED, // 已完成，全部放款且履约保证金已退
        FAILED, // 流标（有效投标不足）或违约终止
        CANCELLED // 撤销（公告期单方，或揭示期经监管批准）
    }

    struct Config {
        string title;
        uint256 budget; // 预算上限
        uint64 commitDeadline; // 承诺截止
        uint64 revealDeadline; // 揭示截止
        uint64 deliveryDeadline; // 交付截止，0 表示不限
        uint16 bidBondBps; // 投标保证金比例（基点，相对预算）
        uint16[] milestoneBps; // 各期放款比例，总和必须为 10000
        bool requireRegistry; // 是否要求资质备案
        bytes32 docHash; // 招标文件哈希，发布即上链，之后不可改
    }

    struct Bid {
        bytes32 commitment;
        uint256 price;
        uint32 order; // 揭示序号，用于并列时定序
        uint8 failCount;
        bool committed;
        bool revealed;
        bool locked; // 连续揭示失败 3 次后锁定
    }

    struct Milestone {
        uint16 bps;
        bytes32 fileHash;
        bool submitted;
        bool released;
        uint64 submittedAt; // 提交时间，用于判断招标方是否逾期不验收
    }

    // ---------- 常量 ----------
    uint16 public constant BPS_DENOMINATOR = 10_000;
    uint8 public constant MAX_REVEAL_FAILURES = 3;
    uint256 public constant FINALIZE_GRACE = 1 days;
    uint256 public constant MIN_BIDDERS = 3;
    uint256 public constant FUND_WINDOW = 7 days;
    uint256 public constant ACCEPT_WINDOW = 7 days;

    // ---------- 不可变 ----------
    address public immutable tenderer;
    address public immutable factory;
    address public immutable registry;
    address public immutable regulator; // 监管（多签）：批准揭示期后的撤销
    bytes32 public immutable docHash;
    uint64 public immutable commitDeadline;
    uint64 public immutable revealDeadline;
    uint64 public immutable deliveryDeadline;
    uint256 public immutable budget;
    uint256 public immutable bidBondAmount;
    bool public immutable requireRegistry;

    // ---------- 状态 ----------
    string public title;
    State public state;
    Escrow public immutable escrow;
    Milestone[] public milestones;

    bytes32[] public addenda; // 澄清补遗哈希，公告期内可追加
    bool public cancelRequested;
    uint64 public cancelRequestedAt;
    uint256 public compensationPool;
    uint64 public fundDeadline; // 定标后 fund 的最后期限

    mapping(address => Bid) public bids;
    address[] public bidders;

    address public winner;
    uint256 public winningPrice;
    uint256 public validReveals;
    uint256 public lowestPrice = type(uint256).max;
    uint32 public lowestOrder;
    uint32 public revealSeq;
    uint256 public releasedAmount;
    uint256 public currentMilestone;

    // ---------- 事件 ----------
    event Committed(address indexed tender, address indexed bidder, bytes32 commitment);
    event Revealed(address indexed tender, address indexed bidder, uint256 price, bool ok);
    event Finalized(address indexed tender, address indexed winner, uint256 price, uint256 validCount, bool failed);
    event Funded(address indexed tender, uint256 amount);
    event MilestoneSubmitted(address indexed tender, uint256 indexed id, bytes32 fileHash);
    event MilestoneReleased(address indexed tender, uint256 indexed id, uint256 amount);
    event PerformanceSlashed(address indexed tender, address indexed winner, uint256 amount);
    event Cancelled(address indexed tender);
    event AddendumAdded(address indexed tender, uint256 indexed id, bytes32 fileHash);
    event CancelRequested(address indexed tender, uint256 pool, uint256 required);
    event CancelApproved(address indexed tender, uint256 compensationPaid);
    event CancelRejected(address indexed tender, uint256 returnedToTenderer);
    event Unfunded(address indexed tender, address indexed winner, uint256 bondReturned);

    // ---------- 错误 ----------
    error WrongState();
    error TooEarly();
    error TooLate();
    error NotAuthorized();
    error NotRegulator();
    error NotWinner();
    error NotCommitted();
    error AlreadyCommitted();
    error AlreadyRevealed();
    error Locked();
    error BadBond();
    error BadAmount();
    error BadSchedule();
    error BadMilestones();
    error BadMilestoneOrder();
    error NotSubmitted();
    error AlreadySubmitted();
    error EmptyHash();
    error ZeroPrice();
    error NotEligible();
    error InsufficientCompensation();
    error AcceptWindowOpen();
    error FundWindowOpen();

    constructor(Config memory cfg, address tenderer_, address registry_, address regulator_) {
        if (cfg.budget == 0) revert BadAmount();
        if (cfg.docHash == bytes32(0)) revert EmptyHash();
        if (cfg.commitDeadline <= block.timestamp) revert BadSchedule();
        if (cfg.revealDeadline <= cfg.commitDeadline) revert BadSchedule();
        if (cfg.deliveryDeadline != 0 && cfg.deliveryDeadline <= cfg.revealDeadline) revert BadSchedule();
        if (cfg.bidBondBps == 0 || cfg.bidBondBps > 5_000) revert BadBond();
        if (cfg.milestoneBps.length == 0 || cfg.milestoneBps.length > 10) revert BadMilestones();

        uint256 sum;
        for (uint256 i; i < cfg.milestoneBps.length; ++i) {
            sum += cfg.milestoneBps[i];
            milestones.push(
                Milestone({bps: cfg.milestoneBps[i], fileHash: bytes32(0), submitted: false, released: false, submittedAt: 0})
            );
        }
        if (sum != BPS_DENOMINATOR) revert BadMilestones();

        title = cfg.title;
        budget = cfg.budget;
        docHash = cfg.docHash;
        commitDeadline = cfg.commitDeadline;
        revealDeadline = cfg.revealDeadline;
        deliveryDeadline = cfg.deliveryDeadline;
        bidBondAmount = (cfg.budget * cfg.bidBondBps) / BPS_DENOMINATOR;
        requireRegistry = cfg.requireRegistry;
        tenderer = tenderer_;
        factory = msg.sender;
        registry = registry_;
        regulator = regulator_;
        state = State.BIDDING;
        escrow = new Escrow(address(this), tenderer_);
    }

    // ---------- 视图：状态惰性推进 ----------

    /// @notice 不写链的状态。过了承诺截止即视为进入揭示期，
    ///         因此不需要 keeper 定时调用任何函数来"切换状态"
    function currentState() public view returns (State) {
        if (state == State.BIDDING && block.timestamp >= commitDeadline) return State.REVEALING;
        return state;
    }

    /// @notice 承诺哈希的口径。commit 与 reveal 共用，前端必须用 abi.encode 对齐
    function commitHashOf(uint256 price, bytes32 salt, address bidder) public view returns (bytes32) {
        return keccak256(abi.encode(price, salt, bidder, block.chainid, address(this)));
    }

    function milestoneCount() external view returns (uint256) {
        return milestones.length;
    }

    function bidderCount() external view returns (uint256) {
        return bidders.length;
    }

    function addendumCount() external view returns (uint256) {
        return addenda.length;
    }

    /// @notice 撤销揭示期项目需要付的补偿金：每个已揭示的投标人一份投标保证金
    function requiredCompensation() public view returns (uint256) {
        return bidBondAmount * validReveals;
    }

    // ---------- S1 公告期补充 ----------

    /// @notice 澄清补遗：公告期内招标方可以追加文件哈希，一条一条留痕，不能删也不能改
    function addAddendum(bytes32 fileHash) external {
        if (msg.sender != tenderer) revert NotAuthorized();
        if (currentState() != State.BIDDING) revert WrongState();
        if (fileHash == bytes32(0)) revert EmptyHash();
        addenda.push(fileHash);
        emit AddendumAdded(address(this), addenda.length - 1, fileHash);
    }

    // ---------- S3 密封承诺 ----------

    /// @notice 投标方提交承诺：只上链哈希，报价明文与盐留在自己手里
    function commit(bytes32 commitment) external payable {
        if (currentState() != State.BIDDING) revert WrongState();
        if (block.timestamp >= commitDeadline) revert TooLate();

        Bid storage b = bids[msg.sender];
        if (b.committed) revert AlreadyCommitted();
        if (msg.value != bidBondAmount) revert BadBond();
        if (requireRegistry && !IBidderRegistry(registry).isEligible(msg.sender)) revert NotEligible();

        b.committed = true;
        b.commitment = commitment;
        bidders.push(msg.sender);

        if (msg.value > 0) escrow.depositBidBond{value: msg.value}(msg.sender);

        emit Committed(address(this), msg.sender, commitment);
    }

    // ---------- S4 开标揭示 ----------

    /// @notice 揭示明文报价。哈希不匹配时不 revert，而是记一次失败并返回 false——
    ///         因为 revert 会回滚计数器，连续失败 3 次就永远锁不住人
    function reveal(uint256 price, bytes32 salt) external returns (bool ok) {
        if (currentState() != State.REVEALING) revert WrongState();
        if (block.timestamp < commitDeadline) revert TooEarly();
        if (block.timestamp > revealDeadline) revert TooLate();

        Bid storage b = bids[msg.sender];
        if (!b.committed) revert NotCommitted();
        if (b.revealed) revert AlreadyRevealed();
        if (b.locked) revert Locked();
        if (price == 0) revert ZeroPrice();

        bytes32 h = commitHashOf(price, salt, msg.sender);
        if (h != b.commitment) {
            unchecked {
                b.failCount += 1;
            }
            if (b.failCount >= MAX_REVEAL_FAILURES) b.locked = true;
            emit Revealed(address(this), msg.sender, 0, false);
            return false;
        }

        b.revealed = true;
        b.price = price;
        unchecked {
            revealSeq += 1;
        }
        b.order = revealSeq;
        unchecked {
            validReveals += 1;
        }
        if (price < lowestPrice) {
            lowestPrice = price;
            lowestOrder = revealSeq;
        }

        emit Revealed(address(this), msg.sender, price, true);
        return true;
    }

    // ---------- S5 定标 ----------

    /// @notice 判定顺序写死在这里，不可改序：时间 → 有效家数 → 预算 → 并列 → 定标 → 落选处理
    function finalize() external {
        if (msg.sender != tenderer && block.timestamp < uint256(revealDeadline) + FINALIZE_GRACE) revert NotAuthorized();
        if (currentState() != State.REVEALING) revert WrongState();
        if (block.timestamp <= revealDeadline) revert TooEarly();

        if (validReveals < MIN_BIDDERS) {
            _fail();
            return;
        }
        if (lowestPrice > budget) {
            _fail();
            return;
        }

        winner = _lowestBidder();
        winningPrice = lowestPrice;
        state = State.AWARDED;
        fundDeadline = uint64(block.timestamp) + uint64(FUND_WINDOW);
        escrow.convertToPerformanceBond(winner);

        _settleLosingBonds(winner);

        emit Finalized(address(this), winner, winningPrice, validReveals, false);
    }

    function _lowestBidder() internal view returns (address winner_) {
        uint256 n = bidders.length;
        for (uint256 i; i < n; ++i) {
            address b = bidders[i];
            Bid storage bid_ = bids[b];
            if (!bid_.revealed) continue;
            if (bid_.price == lowestPrice && bid_.order == lowestOrder) return b;
        }
        revert WrongState();
    }

    function _fail() internal {
        state = State.FAILED;
        _settleLosingBonds(address(0));
        emit Finalized(address(this), address(0), 0, validReveals, true);
    }

    /// @notice 落选处理：揭示过的退还，未揭示的罚没。
    ///         全程只记账不转账，因此不会被某一家拒收拖死
    function _settleLosingBonds(address except_) internal {
        uint256 n = bidders.length;
        for (uint256 i; i < n; ++i) {
            address b = bidders[i];
            if (b == except_) continue;
            if (bids[b].revealed) {
                escrow.refundBidBond(b);
            } else {
                escrow.slashBidBond(b);
            }
        }
    }

    // ---------- S6 履约与验收 ----------

    /// @notice 中标后由招标方存入项目款，托管在 Escrow，此后每期放款不再经人手
    function fund() external payable {
        if (msg.sender != tenderer) revert NotAuthorized();
        if (state != State.AWARDED) revert WrongState();
        if (block.timestamp > fundDeadline) revert TooLate();
        if (msg.value != winningPrice) revert BadAmount();

        state = State.PERFORMING;
        escrow.depositProjectFund{value: msg.value}();
        emit Funded(address(this), msg.value);
    }

    /// @notice 招标方逾期不存项目款：任何人可解约，履约保证金退回中标方（不是罚没）
    function abortUnfunded() external {
        if (state != State.AWARDED) revert WrongState();
        if (block.timestamp <= fundDeadline) revert FundWindowOpen();

        uint256 returned = escrow.performanceBond();
        state = State.FAILED;
        escrow.refundPerformanceBond();
        emit Unfunded(address(this), winner, returned);
    }

    /// @notice 中标方按期提交交付物哈希，必须按顺序，不许跳期领后面期的钱
    function submitMilestone(uint256 id, bytes32 fileHash) external {
        if (state != State.PERFORMING) revert WrongState();
        if (msg.sender != winner) revert NotWinner();
        if (id != currentMilestone) revert BadMilestoneOrder();
        if (fileHash == bytes32(0)) revert EmptyHash();

        Milestone storage m = milestones[id];
        if (m.submitted) revert AlreadySubmitted();

        m.fileHash = fileHash;
        m.submitted = true;
        m.submittedAt = uint64(block.timestamp);
        emit MilestoneSubmitted(address(this), id, fileHash);
    }

    /// @notice 招标方验收并触发放款
    function acceptMilestone(uint256 id) external {
        if (msg.sender != tenderer) revert NotAuthorized();
        if (state != State.PERFORMING) revert WrongState();
        _release(id);
    }

    /// @notice 招标方逾期不验收（超过 ACCEPT_WINDOW）：视为通过，中标方自己把这一期的钱提走
    function claimOverdue(uint256 id) external {
        if (msg.sender != winner) revert NotWinner();
        if (state != State.PERFORMING) revert WrongState();

        Milestone storage m = milestones[id];
        if (!m.submitted) revert NotSubmitted();
        if (block.timestamp <= uint256(m.submittedAt) + ACCEPT_WINDOW) revert AcceptWindowOpen();
        _release(id);
    }

    function _release(uint256 id) internal {
        if (id != currentMilestone) revert BadMilestoneOrder();

        Milestone storage m = milestones[id];
        if (!m.submitted) revert NotSubmitted();
        if (m.released) revert WrongState();

        uint256 amount = (winningPrice * m.bps) / BPS_DENOMINATOR;
        if (id == milestones.length - 1) amount = winningPrice - releasedAmount;

        m.released = true;
        releasedAmount += amount;
        unchecked {
            currentMilestone += 1;
        }

        escrow.releaseMilestone(winner, amount);
        emit MilestoneReleased(address(this), id, amount);

        if (currentMilestone == milestones.length) {
            state = State.COMPLETED;
            escrow.releasePerformanceBond();
        }
    }

    // ---------- S7 罚没与终止 ----------

    /// @notice 超过交付截止仍未完成，任何人可触发罚没履约保证金
    function slashPerformance() external {
        if (state != State.PERFORMING) revert WrongState();
        if (deliveryDeadline == 0) revert TooEarly();
        if (block.timestamp <= deliveryDeadline) revert TooEarly();

        state = State.FAILED;
        uint256 amount = winningPrice; // 记录用，实际以 Escrow 余额为准
        escrow.slashPerformanceBond();
        emit PerformanceSlashed(address(this), winner, amount);
    }

    // ---------- 撤销：公告期单方 / 揭示期需监管批准 ----------

    /// @notice 公告期内招标方可以单方撤销，全额退还所有已缴保证金
    function cancel() external {
        if (msg.sender != tenderer) revert NotAuthorized();
        if (currentState() != State.BIDDING) revert WrongState();

        state = State.CANCELLED;
        uint256 n = bidders.length;
        for (uint256 i; i < n; ++i) {
            escrow.refundBidBond(bidders[i]);
        }
        emit Cancelled(address(this));
    }

    /// @notice 揭示开始后要撤销：先交补偿金（每个已揭示投标人一份保证金），再等监管批
    function requestCancel() external payable {
        if (msg.sender != tenderer) revert NotAuthorized();
        if (currentState() != State.REVEALING) revert WrongState();

        if (!cancelRequested) {
            cancelRequested = true;
            cancelRequestedAt = uint64(block.timestamp);
        }
        if (msg.value > 0) {
            compensationPool += msg.value;
            escrow.depositCompensation{value: msg.value}();
        }
        if (compensationPool < requiredCompensation()) revert InsufficientCompensation();

        emit CancelRequested(address(this), compensationPool, requiredCompensation());
    }

    /// @notice 监管（多签）批准撤销：退所有保证金，给已揭示的投标人发补偿
    function approveCancel() external {
        if (msg.sender != regulator) revert NotRegulator();
        if (!cancelRequested) revert WrongState();
        if (compensationPool < requiredCompensation()) revert InsufficientCompensation();

        state = State.CANCELLED;
        uint256 paid;
        uint256 n = bidders.length;
        for (uint256 i; i < n; ++i) {
            address b = bidders[i];
            escrow.refundBidBond(b);
            if (bids[b].revealed) {
                escrow.payCompensation(b, bidBondAmount);
                paid += bidBondAmount;
            }
        }
        escrow.refundCompensation(tenderer); // 多交的部分退回
        compensationPool = 0;

        emit CancelApproved(address(this), paid);
    }

    /// @notice 监管驳回撤销：补偿金退回招标方，项目继续
    function rejectCancel() external {
        if (msg.sender != regulator) revert NotRegulator();
        if (!cancelRequested) revert WrongState();

        uint256 pool = compensationPool;
        cancelRequested = false;
        compensationPool = 0;
        if (pool > 0) escrow.refundCompensation(tenderer);

        emit CancelRejected(address(this), pool);
    }
}
