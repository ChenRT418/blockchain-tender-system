// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Escrow
/// @notice 单个招标项目的资金托管合约。只做两件事：记账、转账。
///         业务判定（谁中标、哪期该放款）全部由所属 Tender 合约决定，本合约不参与。
///         除放款外，一切退款与罚没都进 withdrawable，由收款方自己来取（pull-over-push）。
contract Escrow {
    // ---------- 错误 ----------
    error NotTender();
    error ZeroAmount();
    error InsufficientFund();
    error TransferFailed();
    error NoFunds();

    // ---------- 不可变 ----------
    address public immutable tender;
    address public immutable tenderer;

    // ---------- 资金状态 ----------
    mapping(address => uint256) public bidBond; // 投标保证金：承诺时缴，三态流转的起点
    mapping(address => uint256) public withdrawable; // 可提取余额：退款、罚没所得都先进这里
    uint256 public performanceBond; // 履约保证金：中标后由投标保证金整体转入
    address public performer; // 中标人
    uint256 public projectFund; // 项目款：中标后由招标方存入
    uint256 public released; // 已放款总额
    uint256 public compensationPool; // 撤销补偿池：招标方出资，监管批准后发给已揭示的投标人

    // ---------- 合计（供不变量测试用）----------
    uint256 public bidBondTotal;
    uint256 public withdrawableTotal;

    // ---------- 事件 ----------
    event BidBondDeposited(address indexed bidder, uint256 amount);
    event ConvertedToPerformanceBond(address indexed bidder, uint256 amount);
    event ProjectFunded(uint256 amount);
    event MilestoneReleased(address indexed to, uint256 amount);
    event BondSlashed(address indexed from, uint256 amount, address indexed to);
    event BondRefunded(address indexed to, uint256 amount);
    event CompensationDeposited(uint256 amount, uint256 pool);
    event CompensationPaid(address indexed to, uint256 amount);
    event CompensationRefunded(address indexed to, uint256 amount);
    event Withdrawn(address indexed to, uint256 amount);

    modifier onlyTender() {
        if (msg.sender != tender) revert NotTender();
        _;
    }

    constructor(address tender_, address tenderer_) {
        tender = tender_;
        tenderer = tenderer_;
    }

    // ---------- 只允许 Tender 调用 ----------

    /// @notice 投标方承诺时缴纳保证金，由 Tender 代收后转入
    function depositBidBond(address bidder) external payable onlyTender {
        if (msg.value == 0) revert ZeroAmount();
        bidBond[bidder] += msg.value;
        bidBondTotal += msg.value;
        emit BidBondDeposited(bidder, msg.value);
    }

    /// @notice 中标：投标保证金整体转为履约保证金。金额不足由 Tender 侧规则保证
    function convertToPerformanceBond(address bidder) external onlyTender {
        uint256 amount = bidBond[bidder];
        if (amount == 0) revert ZeroAmount();
        bidBond[bidder] = 0;
        bidBondTotal -= amount;
        performanceBond = amount;
        performer = bidder;
        emit ConvertedToPerformanceBond(bidder, amount);
    }

    /// @notice 中标后招标方存入项目款，此后按里程碑自动放款
    function depositProjectFund() external payable onlyTender {
        if (msg.value == 0) revert ZeroAmount();
        projectFund += msg.value;
        emit ProjectFunded(msg.value);
    }

    /// @notice 按里程碑放款，直接转给中标人（唯一使用 push 的地方，因为收款方是确定的 EOA）
    function releaseMilestone(address to, uint256 amount) external onlyTender {
        if (amount > projectFund) revert InsufficientFund();
        projectFund -= amount;
        released += amount;
        (bool ok, ) = payable(to).call{value: amount}("");
        if (!ok) revert TransferFailed();
        emit MilestoneReleased(to, amount);
    }

    /// @notice 罚没投标保证金（未揭示、违规），记入招标方可提取余额
    function slashBidBond(address bidder) external onlyTender {
        uint256 amount = bidBond[bidder];
        if (amount == 0) revert ZeroAmount();
        bidBond[bidder] = 0;
        bidBondTotal -= amount;
        withdrawable[tenderer] += amount;
        withdrawableTotal += amount;
        emit BondSlashed(bidder, amount, tenderer);
    }

    /// @notice 退还投标保证金，记入投标方可提取余额。幂等：金额为 0 时静默返回
    function refundBidBond(address bidder) external onlyTender {
        uint256 amount = bidBond[bidder];
        if (amount == 0) return;
        bidBond[bidder] = 0;
        bidBondTotal -= amount;
        withdrawable[bidder] += amount;
        withdrawableTotal += amount;
        emit BondRefunded(bidder, amount);
    }

    /// @notice 罚没履约保证金（逾期未履约），记入招标方可提取余额
    function slashPerformanceBond() external onlyTender {
        uint256 amount = performanceBond;
        if (amount == 0) revert ZeroAmount();
        performanceBond = 0;
        withdrawable[tenderer] += amount;
        withdrawableTotal += amount;
        emit BondSlashed(performer, amount, tenderer);
    }

    /// @notice 全部里程碑完成后退还履约保证金，记入中标方可提取余额
    function releasePerformanceBond() external onlyTender {
        uint256 amount = performanceBond;
        if (amount == 0) return;
        performanceBond = 0;
        withdrawable[performer] += amount;
        withdrawableTotal += amount;
        emit BondRefunded(performer, amount);
    }

    /// @notice 招标方逾期不存项目款时，履约保证金退回中标方（不是罚没）
    function refundPerformanceBond() external onlyTender {
        uint256 amount = performanceBond;
        if (amount == 0) return;
        performanceBond = 0;
        withdrawable[performer] += amount;
        withdrawableTotal += amount;
        emit BondRefunded(performer, amount);
    }

    /// @notice 撤销项目时的补偿金存入，由招标方随撤销申请一起转入
    function depositCompensation() external payable onlyTender {
        if (msg.value == 0) revert ZeroAmount();
        compensationPool += msg.value;
        emit CompensationDeposited(msg.value, compensationPool);
    }

    /// @notice 监管批准撤销后，把补偿金发给已揭示的投标人
    function payCompensation(address to, uint256 amount) external onlyTender {
        if (amount == 0) revert ZeroAmount();
        if (amount > compensationPool) revert InsufficientFund();
        compensationPool -= amount;
        withdrawable[to] += amount;
        withdrawableTotal += amount;
        emit CompensationPaid(to, amount);
    }

    /// @notice 撤销被驳回，补偿池退回招标方
    function refundCompensation(address to) external onlyTender {
        uint256 amount = compensationPool;
        if (amount == 0) return;
        compensationPool = 0;
        withdrawable[to] += amount;
        withdrawableTotal += amount;
        emit CompensationRefunded(to, amount);
    }

    // ---------- 任何人可调用 ----------

    /// @notice 拉取自己的余额。先清零再转账，防重入
    function withdraw() external {
        uint256 amount = withdrawable[msg.sender];
        if (amount == 0) revert NoFunds();
        withdrawable[msg.sender] = 0;
        withdrawableTotal -= amount;
        (bool ok, ) = payable(msg.sender).call{value: amount}("");
        if (!ok) revert TransferFailed();
        emit Withdrawn(msg.sender, amount);
    }

    // ---------- 视图 ----------

    /// @notice 本合约应持有的全部资金 = 各负债之和。不变量测试直接断言这条
    function totalLiabilities() external view returns (uint256) {
        return bidBondTotal + withdrawableTotal + performanceBond + projectFund + compensationPool;
    }
}
