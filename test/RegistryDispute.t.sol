// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {BidderRegistry} from "../src/BidderRegistry.sol";
import {Dispute} from "../src/Dispute.sol";
import {Multisig} from "../src/Multisig.sol";

contract RegistryTest is Test {
    BidderRegistry internal registry;

    address internal admin = address(this);
    address internal alice = makeAddr("alice");

    function setUp() public {
        registry = new BidderRegistry(admin);
    }

    function _applyAndApprove(address who) internal {
        vm.prank(who);
        registry.applyLicense(keccak256("license-a"), 3, 0);
        registry.approve(who);
    }

    function test_Apply_IsPendingNotEligible() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);

        // 关键：申请完不等于能投标，必须等链下审核通过
        assertFalse(registry.isEligible(alice));
        assertEq(uint8(_statusOf(alice)), uint8(BidderRegistry.Status.Pending));
    }

    function test_Approve_BecomesEligible() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);
        registry.approve(alice);

        assertTrue(registry.isEligible(alice));
        (bytes32 hash, uint8 level, uint64 expiresAt, BidderRegistry.Status st, , ) = registry.bidders(alice);
        assertEq(hash, keccak256("license-a"));
        assertEq(level, 3);
        assertEq(expiresAt, 0);
        assertEq(uint8(st), uint8(BidderRegistry.Status.Active));
    }

    function test_Apply_Revert_Duplicate() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);

        vm.prank(alice);
        vm.expectRevert(BidderRegistry.AlreadyApplied.selector);
        registry.applyLicense(keccak256("license-b"), 4, 0);
    }

    function test_Reject_ReturnsToNone() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);

        registry.reject(alice, "blurry license");
        assertEq(uint8(_statusOf(alice)), uint8(BidderRegistry.Status.None));
        assertFalse(registry.isEligible(alice));

        // 驳回后可以补材料重新申请
        vm.prank(alice);
        registry.applyLicense(keccak256("license-c"), 2, 0);
        assertEq(uint8(_statusOf(alice)), uint8(BidderRegistry.Status.Pending));
    }

    function test_Approve_Revert_NotPending() public {
        vm.expectRevert(BidderRegistry.NotPending.selector);
        registry.approve(alice);
    }

    function test_Suspend_MakesIneligible() public {
        _applyAndApprove(alice);

        registry.suspend(alice);
        assertFalse(registry.isEligible(alice));

        registry.resume(alice);
        assertTrue(registry.isEligible(alice));
    }

    function test_Revoke_MakesIneligible() public {
        _applyAndApprove(alice);

        registry.revoke(alice);
        assertFalse(registry.isEligible(alice));
        assertEq(uint8(_statusOf(alice)), uint8(BidderRegistry.Status.Revoked));
    }

    function test_Expired_IsIneligible() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, uint64(block.timestamp + 1 days));
        registry.approve(alice);
        assertTrue(registry.isEligible(alice));

        vm.warp(block.timestamp + 2 days);
        assertFalse(registry.isEligible(alice));
    }

    function test_OnlyAdminCanApprove() public {
        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);

        vm.prank(alice);
        vm.expectRevert(BidderRegistry.NotAdmin.selector);
        registry.approve(alice);
    }

    function test_Suspend_Revert_NotRegistered() public {
        vm.expectRevert(BidderRegistry.NotRegistered.selector);
        registry.suspend(alice);
    }

    function _statusOf(address who) internal view returns (BidderRegistry.Status st) {
        (, , , st, , ) = registry.bidders(who);
    }
}

/// @notice 管理员上多签：单独一个人批不动，必须 2/3
contract MultisigAdminTest is Test {
    Multisig internal ms;
    BidderRegistry internal registry;

    address internal o1 = makeAddr("o1");
    address internal o2 = makeAddr("o2");
    address internal o3 = makeAddr("o3");
    address internal alice = makeAddr("alice");

    function setUp() public {
        address[] memory owners = new address[](3);
        owners[0] = o1;
        owners[1] = o2;
        owners[2] = o3;
        ms = new Multisig(owners, 2);
        registry = new BidderRegistry(address(ms));

        vm.prank(alice);
        registry.applyLicense(keccak256("license-a"), 3, 0);
    }

    function _approveProposal() internal returns (uint256 id) {
        bytes memory data = abi.encodeCall(BidderRegistry.approve, (alice));
        vm.prank(o1);
        id = ms.submit(address(registry), 0, data, "approve alice");
    }

    function test_SingleOwnerCannotApprove() public {
        uint256 id = _approveProposal();
        // 只有一个 owner 确认时执行会失败
        vm.expectRevert(Multisig.NotEnoughConfirmations.selector);
        ms.execute(id);
        assertFalse(registry.isEligible(alice));
    }

    function test_TwoOwnersCanApprove() public {
        uint256 id = _approveProposal();

        vm.prank(o2);
        ms.confirm(id);
        ms.execute(id);

        assertTrue(registry.isEligible(alice));
    }

    function test_CannotConfirmTwice() public {
        uint256 id = _approveProposal();
        vm.prank(o1);
        vm.expectRevert(Multisig.AlreadyConfirmed.selector);
        ms.confirm(id);
    }

    function test_NonOwnerCannotPropose() public {
        bytes memory data = abi.encodeCall(BidderRegistry.approve, (alice));
        vm.prank(alice);
        vm.expectRevert(Multisig.NotOwner.selector);
        ms.submit(address(registry), 0, data, "hack");
    }

    function test_ThresholdIsTwo() public view {
        assertEq(ms.threshold(), 2);
        assertEq(ms.ownerCount(), 3);
    }
}

contract DisputeTest is Test {
    Dispute internal dispute;

    address internal arbiter = address(this);
    address internal claimant = makeAddr("claimant");
    address internal tender = makeAddr("tender");
    address internal outsider = makeAddr("outsider");

    function setUp() public {
        dispute = new Dispute(arbiter);
    }

    function test_FileCase() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("evidence-1"));
        assertEq(id, 1);
        assertEq(dispute.caseCount(), 1);
        assertEq(dispute.evidenceOf(id, claimant).length, 1);
    }

    function test_SubmitEvidence_BothSides() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("e1"));

        vm.prank(claimant);
        dispute.submitEvidence(id, keccak256("e2"));
        vm.prank(tender);
        dispute.submitEvidence(id, keccak256("e3"));

        assertEq(dispute.evidenceOf(id, claimant).length, 2);
        assertEq(dispute.evidenceOf(id, tender).length, 1);
    }

    function test_SubmitEvidence_Revert_Outsider() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("e1"));

        vm.prank(outsider);
        vm.expectRevert(Dispute.NotParty.selector);
        dispute.submitEvidence(id, keccak256("e2"));
    }

    function test_Rule_OnlyArbiter() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("e1"));

        vm.prank(claimant);
        vm.expectRevert(Dispute.NotArbiter.selector);
        dispute.rule(id, 1);
    }

    function test_Rule_SetsFinalState() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("e1"));

        dispute.rule(id, 2);

        (, , , , Dispute.Status st, uint8 ruling, , uint64 ruledAt) = dispute.cases(id);
        assertEq(uint8(st), uint8(Dispute.Status.Ruled));
        assertEq(ruling, 2);
        assertGt(ruledAt, 0);
    }

    function test_Rule_Revert_DoubleRuling() public {
        vm.prank(claimant);
        uint256 id = dispute.fileCase(tender, keccak256("e1"));
        dispute.rule(id, 1);

        vm.expectRevert(Dispute.WrongStatus.selector);
        dispute.rule(id, 2);
    }

    function test_FileCase_Revert_EmptyHash() public {
        vm.prank(claimant);
        vm.expectRevert(Dispute.EmptyHash.selector);
        dispute.fileCase(tender, bytes32(0));
    }
}
