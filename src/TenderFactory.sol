// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Tender} from "./Tender.sol";

/// @title TenderFactory
/// @notice 统一创建招标实例并登记索引。只负责"造"和"记"，不参与任何业务判定，
///         避免工厂变成第二个权限中心（否则工厂 owner 就能影响所有项目）。
contract TenderFactory {
    error NoTenders();

    address public immutable registry;
    address public immutable regulator; // 各项目共用同一个监管（多签）地址

    address[] public tenders;
    mapping(address => address[]) public tendererIndex;

    event TenderCreated(
        address indexed tender,
        address indexed tenderer,
        string title,
        uint256 budget,
        uint64 commitDeadline,
        uint64 revealDeadline
    );

    constructor(address registry_, address regulator_) {
        registry = registry_;
        regulator = regulator_;
    }

    function createTender(Tender.Config calldata cfg) external returns (address tender) {
        tender = address(new Tender(cfg, msg.sender, registry, regulator));
        tenders.push(tender);
        tendererIndex[msg.sender].push(tender);
        emit TenderCreated(tender, msg.sender, cfg.title, cfg.budget, cfg.commitDeadline, cfg.revealDeadline);
    }

    function tenderCount() external view returns (uint256) {
        return tenders.length;
    }

    function tendersOf(address tenderer) external view returns (address[] memory) {
        return tendererIndex[tenderer];
    }

    /// @notice 分页拉取，避免前端一次拉全量
    function page(uint256 offset, uint256 limit) external view returns (address[] memory list) {
        uint256 n = tenders.length;
        if (offset >= n) return new address[](0);
        uint256 end = offset + limit;
        if (end > n) end = n;
        list = new address[](end - offset);
        for (uint256 i = offset; i < end; ++i) {
            list[i - offset] = tenders[i];
        }
    }

    function lastTender() external view returns (address) {
        uint256 n = tenders.length;
        if (n == 0) revert NoTenders();
        return tenders[n - 1];
    }
}
