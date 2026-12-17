// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

interface IBidderRegistry {
    function isEligible(address bidder) external view returns (bool);
}

/// @title BidderRegistry
/// @notice 投标方资质：链下审核、链上存状态。
///
/// 状态机：未申请 → 待审核(Pending) → 正常(Active) → 暂停(Suspended) → 注销(Revoked)
/// - 申请由企业自己做（只写证照哈希，不写原文）
/// - 审核只有管理员能做，而管理员是一个多签地址，单点权限变成提案 + 多签
/// - isEligible 只认 Active：待审核、暂停、注销、过期一律不能投标
contract BidderRegistry {
    enum Status {
        None,
        Pending,
        Active,
        Suspended,
        Revoked
    }

    struct Bidder {
        bytes32 licenseHash; // 营业执照的 SHA-256，原文链下留存
        uint8 level; // 资质等级 1~5
        uint64 expiresAt; // 有效期，0 表示长期
        Status status;
        uint64 appliedAt;
        uint64 reviewedAt;
    }

    error AlreadyApplied();
    error NotRegistered();
    error NotAdmin();
    error NotPending();
    error EmptyHash();
    error BadLevel();

    address public immutable admin;
    mapping(address => Bidder) public bidders;

    event Applied(address indexed bidder, bytes32 licenseHash, uint8 level, uint64 expiresAt);
    event Approved(address indexed bidder, uint8 level);
    event Rejected(address indexed bidder, string reason);
    event StatusChanged(address indexed bidder, Status from, Status to);

    modifier onlyAdmin() {
        if (msg.sender != admin) revert NotAdmin();
        _;
    }

    constructor(address admin_) {
        admin = admin_;
    }

    /// @notice 企业提交备案申请，进入待审核（apply 是 Solidity 保留字，函数名用 applyLicense）
    function applyLicense(bytes32 licenseHash, uint8 level, uint64 expiresAt) external {
        if (bidders[msg.sender].status != Status.None) revert AlreadyApplied();
        if (licenseHash == bytes32(0)) revert EmptyHash();
        if (level == 0 || level > 5) revert BadLevel();
        bidders[msg.sender] = Bidder({
            licenseHash: licenseHash,
            level: level,
            expiresAt: expiresAt,
            status: Status.Pending,
            appliedAt: uint64(block.timestamp),
            reviewedAt: 0
        });
        emit Applied(msg.sender, licenseHash, level, expiresAt);
    }

    /// @notice 管理员（多签）审核通过
    function approve(address bidder) external onlyAdmin {
        Bidder storage b = bidders[bidder];
        if (b.status != Status.Pending) revert NotPending();
        b.status = Status.Active;
        b.reviewedAt = uint64(block.timestamp);
        emit Approved(bidder, b.level);
    }

    /// @notice 驳回：退回未申请状态，企业可以改了材料重新申请
    function reject(address bidder, string calldata reason) external onlyAdmin {
        Bidder storage b = bidders[bidder];
        if (b.status != Status.Pending) revert NotPending();
        b.status = Status.None;
        b.reviewedAt = uint64(block.timestamp);
        emit Rejected(bidder, reason);
    }

    function suspend(address bidder) external onlyAdmin {
        _setStatus(bidder, Status.Suspended);
    }

    function resume(address bidder) external onlyAdmin {
        _setStatus(bidder, Status.Active);
    }

    function revoke(address bidder) external onlyAdmin {
        _setStatus(bidder, Status.Revoked);
    }

    /// @notice Tender 在 commit 时调用。待审核、暂停、注销、过期都不算合格
    function isEligible(address bidder) public view returns (bool) {
        Bidder storage b = bidders[bidder];
        if (b.status != Status.Active) return false;
        if (b.expiresAt != 0 && block.timestamp > b.expiresAt) return false;
        return true;
    }

    function statusOf(address bidder) external view returns (Status) {
        return bidders[bidder].status;
    }

    function _setStatus(address bidder, Status to) internal {
        Bidder storage b = bidders[bidder];
        if (b.status == Status.None) revert NotRegistered();
        Status from = b.status;
        b.status = to;
        b.reviewedAt = uint64(block.timestamp);
        emit StatusChanged(bidder, from, to);
    }
}
