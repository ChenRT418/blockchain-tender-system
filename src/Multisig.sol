// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Multisig
/// @notice 最小可用的 N-of-M 多签：任意 owner 提案（提交即算自己一票），
///         其余 owner 逐个确认，票数达到阈值后任何人都可以执行。
///         项目里用它担任资质管理员与争议仲裁者——单点权限变成一份可审计的提案记录。
/// @dev 只做通用调用转发，不含业务逻辑；被管的合约不需要知道自己背后是多签。
contract Multisig {
    struct Proposal {
        address to;
        uint256 value;
        bytes data;
        uint256 confirmations;
        bool executed;
        uint64 createdAt;
        string note;
    }

    error NotOwner();
    error BadOwnerSet();
    error NotFound();
    error AlreadyExecuted();
    error AlreadyConfirmed();
    error NotEnoughConfirmations();
    error CallFailed();
    error EmptyTarget();

    address[] public owners;
    mapping(address => bool) public isOwner;
    uint256 public threshold;

    uint256 public proposalCount;
    mapping(uint256 => Proposal) internal _proposals;
    mapping(uint256 => mapping(address => bool)) public confirmedBy;

    event ProposalCreated(uint256 indexed id, address indexed proposer, address to, string note);
    event Confirmed(uint256 indexed id, address indexed owner, uint256 confirmations);
    event Executed(uint256 indexed id, bytes result);
    event ThresholdChanged(uint256 threshold);

    modifier onlyOwner() {
        if (!isOwner[msg.sender]) revert NotOwner();
        _;
    }

    constructor(address[] memory owners_, uint256 threshold_) {
        if (owners_.length < 2 || threshold_ == 0 || threshold_ > owners_.length) revert BadOwnerSet();
        for (uint256 i; i < owners_.length; ++i) {
            address o = owners_[i];
            if (o == address(0) || isOwner[o]) revert BadOwnerSet();
            isOwner[o] = true;
            owners.push(o);
        }
        threshold = threshold_;
        emit ThresholdChanged(threshold_);
    }

    receive() external payable {}

    function ownerCount() external view returns (uint256) {
        return owners.length;
    }

    function proposalOf(uint256 id)
        external
        view
        returns (address to, uint256 value, bytes memory data, uint256 confirmations, bool executed, uint64 createdAt, string memory note)
    {
        Proposal storage p = _proposals[id];
        return (p.to, p.value, p.data, p.confirmations, p.executed, p.createdAt, p.note);
    }

    /// @notice 提案：提交者自动投自己一票
    function submit(address to, uint256 value, bytes calldata data, string calldata note)
        external
        onlyOwner
        returns (uint256 id)
    {
        if (to == address(0)) revert EmptyTarget();
        id = ++proposalCount;
        _proposals[id] = Proposal({
            to: to,
            value: value,
            data: data,
            confirmations: 0,
            executed: false,
            createdAt: uint64(block.timestamp),
            note: note
        });
        emit ProposalCreated(id, msg.sender, to, note);
        _confirm(id);
    }

    function confirm(uint256 id) external onlyOwner {
        _confirm(id);
    }

    /// @notice 票数够就能执行，谁执行不影响结果
    function execute(uint256 id) external returns (bytes memory result) {
        Proposal storage p = _proposals[id];
        if (p.to == address(0)) revert NotFound();
        if (p.executed) revert AlreadyExecuted();
        if (p.confirmations < threshold) revert NotEnoughConfirmations();
        p.executed = true;
        (bool ok, bytes memory ret) = p.to.call{value: p.value}(p.data);
        if (!ok) revert CallFailed();
        emit Executed(id, ret);
        return ret;
    }

    function _confirm(uint256 id) internal {
        Proposal storage p = _proposals[id];
        if (p.to == address(0)) revert NotFound();
        if (p.executed) revert AlreadyExecuted();
        if (confirmedBy[id][msg.sender]) revert AlreadyConfirmed();
        confirmedBy[id][msg.sender] = true;
        p.confirmations += 1;
        emit Confirmed(id, msg.sender, p.confirmations);
    }
}
