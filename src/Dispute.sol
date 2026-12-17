// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title Dispute
/// @notice 争议立案与裁决（演示级，不接资金）。真正扣款仍由 Tender / Escrow 执行，
///         本合约只留"谁在什么时候提交了什么证据、谁怎么裁的"这条可追溯记录。
/// @dev arbiter 传的是多签地址：裁决不是一个人按一下，而是一份提案加两票确认。
contract Dispute {
    enum Status {
        Open,
        Ruled,
        Closed
    }

    struct Case {
        address tender;
        address claimant;
        uint256 tendererEvidenceCount;
        uint256 claimantEvidenceCount;
        Status status;
        uint8 ruling; // 0 未裁，1 支持招标方，2 支持中标方，3 各半
        uint64 filedAt;
        uint64 ruledAt;
    }

    error NotArbiter();
    error NotParty();
    error WrongStatus();
    error EmptyHash();

    address public immutable arbiter;
    uint256 public caseCount;
    mapping(uint256 => Case) public cases;
    mapping(uint256 => mapping(address => bytes32[])) private evidence;

    event CaseFiled(uint256 indexed id, address indexed tender, address indexed claimant);
    event EvidenceSubmitted(uint256 indexed id, address indexed party, bytes32 fileHash);
    event Ruled(uint256 indexed id, uint8 ruling);

    modifier onlyArbiter() {
        if (msg.sender != arbiter) revert NotArbiter();
        _;
    }

    constructor(address arbiter_) {
        arbiter = arbiter_;
    }

    function fileCase(address tender, bytes32 evidenceHash) external returns (uint256 id) {
        if (evidenceHash == bytes32(0)) revert EmptyHash();
        id = ++caseCount;
        cases[id] = Case({
            tender: tender,
            claimant: msg.sender,
            tendererEvidenceCount: 0,
            claimantEvidenceCount: 0,
            status: Status.Open,
            ruling: 0,
            filedAt: uint64(block.timestamp),
            ruledAt: 0
        });
        emit CaseFiled(id, tender, msg.sender);
        _addEvidence(id, msg.sender, evidenceHash);
    }

    function submitEvidence(uint256 id, bytes32 fileHash) external {
        Case storage c = cases[id];
        if (c.status != Status.Open) revert WrongStatus();
        if (msg.sender != c.claimant && msg.sender != c.tender) revert NotParty();
        if (fileHash == bytes32(0)) revert EmptyHash();
        _addEvidence(id, msg.sender, fileHash);
    }

    function rule(uint256 id, uint8 ruling) external onlyArbiter {
        Case storage c = cases[id];
        if (c.status != Status.Open) revert WrongStatus();
        if (ruling == 0 || ruling > 3) revert WrongStatus();
        c.status = Status.Ruled;
        c.ruling = ruling;
        c.ruledAt = uint64(block.timestamp);
        emit Ruled(id, ruling);
    }

    function evidenceOf(uint256 id, address party) external view returns (bytes32[] memory) {
        return evidence[id][party];
    }

    function _addEvidence(uint256 id, address party, bytes32 fileHash) internal {
        evidence[id][party].push(fileHash);
        Case storage c = cases[id];
        if (party == c.claimant) {
            c.claimantEvidenceCount += 1;
        } else {
            c.tendererEvidenceCount += 1;
        }
        emit EvidenceSubmitted(id, party, fileHash);
    }
}
