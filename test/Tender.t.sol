// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {console2} from "forge-std/console2.sol";
import {Tender} from "../src/Tender.sol";
import {TenderFactory} from "../src/TenderFactory.sol";
import {Escrow} from "../src/Escrow.sol";
import {BidderRegistry} from "../src/BidderRegistry.sol";
import {Multisig} from "../src/Multisig.sol";

/// @notice 一个拒收以太的投标方：用来验证 pull 模式下"一家收不了钱，不拖累别人"
contract RejectEtherBidder {
    function bid(Tender t, bytes32 h) external payable {
        t.commit{value: msg.value}(h);
    }

    function doReveal(Tender t, uint256 price, bytes32 salt) external {
        t.reveal(price, salt);
    }

    receive() external payable {
        revert("reject ether");
    }
}

contract TenderTest is Test {
    TenderFactory internal factory;
    BidderRegistry internal registry;
    Multisig internal ms;
    address internal regulator;
    Tender internal tender;
    Escrow internal escrow;

    address internal tenderer = makeAddr("tenderer");
    address internal alice = makeAddr("alice");
    address internal bob = makeAddr("bob");
    address internal carol = makeAddr("carol");
    address internal dave = makeAddr("dave");

    address[3] internal owners;

    uint256 internal constant BUDGET = 10 ether;
    uint16 internal constant BID_BOND_BPS = 500; // 5%
    uint256 internal constant BOND = 0.5 ether;

    bytes32 internal constant SALT_A = keccak256("salt-a");
    bytes32 internal constant SALT_B = keccak256("salt-b");
    bytes32 internal constant SALT_C = keccak256("salt-c");
    bytes32 internal constant SALT_D = keccak256("salt-d");

    uint64 internal commitDeadline;
    uint64 internal revealDeadline;
    uint64 internal deliveryDeadline;

    function setUp() public {
        // 3 个 owner、2 票通过的多签，同时担任资质管理员与撤销批准人
        owners[0] = makeAddr("owner1");
        owners[1] = makeAddr("owner2");
        owners[2] = makeAddr("owner3");
        address[] memory ownerList = new address[](3);
        ownerList[0] = owners[0];
        ownerList[1] = owners[1];
        ownerList[2] = owners[2];
        ms = new Multisig(ownerList, 2);
        regulator = address(ms);

        registry = new BidderRegistry(address(ms));
        factory = new TenderFactory(address(registry), regulator);

        commitDeadline = uint64(block.timestamp + 5 minutes);
        revealDeadline = uint64(block.timestamp + 15 minutes);
        deliveryDeadline = uint64(block.timestamp + 30 days);

        uint16[] memory bps = new uint16[](3);
        bps[0] = 3000;
        bps[1] = 4000;
        bps[2] = 3000;

        Tender.Config memory cfg = Tender.Config({
            title: "Test Tender",
            budget: BUDGET,
            commitDeadline: commitDeadline,
            revealDeadline: revealDeadline,
            deliveryDeadline: deliveryDeadline,
            bidBondBps: BID_BOND_BPS,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });

        vm.prank(tenderer);
        tender = Tender(factory.createTender(cfg));
        escrow = tender.escrow();

        vm.deal(alice, 100 ether);
        vm.deal(bob, 100 ether);
        vm.deal(carol, 100 ether);
        vm.deal(dave, 100 ether);
        vm.deal(tenderer, 200 ether);
    }

    // ---------- 内部助手 ----------

    /// @notice 资质审核走 2/3 多签：一个 owner 提不动，必须两个人确认
    function _approveLicenseViaMultisig(address who) internal {
        bytes memory data = abi.encodeCall(BidderRegistry.approve, (who));
        vm.prank(owners[0]);
        uint256 id = ms.submit(address(registry), 0, data, "approve license");
        vm.prank(owners[1]);
        ms.confirm(id);
        ms.execute(id);
    }

    /// @notice 监管批准撤销也走同一份多签
    function _regulatorCall(bytes memory data, string memory note) internal {
        vm.prank(owners[0]);
        uint256 id = ms.submit(address(tender), 0, data, note);
        vm.prank(owners[1]);
        ms.confirm(id);
        ms.execute(id);
    }

    function _offer(address bidder, uint256 price, bytes32 salt) internal {
        bytes32 h = tender.commitHashOf(price, salt, bidder);
        vm.prank(bidder);
        tender.commit{value: BOND}(h);
    }

    function _revealAs(address bidder, uint256 price, bytes32 salt) internal returns (bool ok) {
        vm.prank(bidder);
        ok = tender.reveal(price, salt);
    }

    function _finalizeAsTenderer() internal {
        vm.prank(tenderer);
        tender.finalize();
    }

    function _threeBidsAndReveal() internal {
        _offer(alice, 9 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);
        _offer(carol, 7.5 ether, SALT_C);
        vm.warp(commitDeadline);
        _revealAs(alice, 9 ether, SALT_A);
        _revealAs(bob, 8 ether, SALT_B);
        _revealAs(carol, 7.5 ether, SALT_C);
        vm.warp(uint256(revealDeadline) + 1);
    }

    // ---------- 创建 ----------

    function test_CreateTender_InitialState() public view {
        assertEq(uint8(tender.state()), uint8(Tender.State.BIDDING));
        assertEq(tender.budget(), BUDGET);
        assertEq(tender.bidBondAmount(), BOND);
        assertEq(tender.milestoneCount(), 3);
        assertEq(tender.tenderer(), tenderer);
        assertEq(address(tender.escrow()), address(escrow));
        assertEq(factory.tenderCount(), 1);
    }

    function test_CreateTender_Revert_BadSchedule() public {
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;
        Tender.Config memory cfg = Tender.Config({
            title: "bad",
            budget: 1 ether,
            commitDeadline: uint64(block.timestamp), // 不晚于当前时间
            revealDeadline: uint64(block.timestamp + 1 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        vm.expectRevert(Tender.BadSchedule.selector);
        factory.createTender(cfg);
    }

    function test_CreateTender_Revert_RevealBeforeCommit() public {
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;
        Tender.Config memory cfg = Tender.Config({
            title: "bad",
            budget: 1 ether,
            commitDeadline: uint64(block.timestamp + 2 hours),
            revealDeadline: uint64(block.timestamp + 1 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        vm.expectRevert(Tender.BadSchedule.selector);
        factory.createTender(cfg);
    }

    function test_CreateTender_Revert_BadMilestones() public {
        uint16[] memory bps = new uint16[](2);
        bps[0] = 5000;
        bps[1] = 4000; // 合计 9000
        Tender.Config memory cfg = Tender.Config({
            title: "bad",
            budget: 1 ether,
            commitDeadline: uint64(block.timestamp + 1 hours),
            revealDeadline: uint64(block.timestamp + 2 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        vm.expectRevert(Tender.BadMilestones.selector);
        factory.createTender(cfg);
    }

    function test_CreateTender_Revert_BudgetZero() public {
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;
        Tender.Config memory cfg = Tender.Config({
            title: "bad",
            budget: 0,
            commitDeadline: uint64(block.timestamp + 1 hours),
            revealDeadline: uint64(block.timestamp + 2 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        vm.expectRevert(Tender.BadAmount.selector);
        factory.createTender(cfg);
    }

    // ---------- S3 承诺 ----------

    function test_Commit_Success() public {
        _offer(alice, 9 ether, SALT_A);

        assertEq(escrow.bidBond(alice), BOND);
        assertEq(tender.bidderCount(), 1);
        (, , , , bool committed, , ) = tender.bids(alice);
        assertTrue(committed);
        assertEq(address(escrow).balance, BOND);
    }

    function test_Commit_Revert_WrongBond() public {
        bytes32 h = tender.commitHashOf(9 ether, SALT_A, alice);
        vm.prank(alice);
        vm.expectRevert(Tender.BadBond.selector);
        tender.commit{value: 0.4 ether}(h);
    }

    function test_Commit_Revert_Duplicate() public {
        _offer(alice, 9 ether, SALT_A);
        bytes32 h2 = tender.commitHashOf(8 ether, SALT_B, alice);
        vm.prank(alice);
        vm.expectRevert(Tender.AlreadyCommitted.selector);
        tender.commit{value: BOND}(h2);
    }

    function test_Commit_Revert_AfterDeadline() public {
        vm.warp(uint256(commitDeadline) + 1);
        bytes32 h = tender.commitHashOf(9 ether, SALT_A, alice);
        vm.prank(alice);
        vm.expectRevert(Tender.WrongState.selector);
        tender.commit{value: BOND}(h);
    }

    function test_Commit_Revert_NotEligibleWhenRegistryRequired() public {
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;
        Tender.Config memory cfg = Tender.Config({
            title: "gated",
            budget: 1 ether,
            commitDeadline: uint64(block.timestamp + 1 hours),
            revealDeadline: uint64(block.timestamp + 2 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: true,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        Tender gated = Tender(factory.createTender(cfg));

        uint256 bond = gated.bidBondAmount();
        bytes32 h = gated.commitHashOf(0.9 ether, SALT_A, alice);
        vm.prank(alice);
        vm.expectRevert(Tender.NotEligible.selector);
        gated.commit{value: bond}(h);

        // 申请 → 多签 2/3 审核通过后才算备案
        vm.prank(alice);
        registry.applyLicense(keccak256("license"), 3, 0);
        _approveLicenseViaMultisig(alice);
        vm.prank(alice);
        gated.commit{value: bond}(h);
        assertEq(gated.bidderCount(), 1);
    }

    // ---------- S4 揭示 ----------

    function test_Reveal_Success() public {
        _offer(alice, 9 ether, SALT_A);
        vm.warp(commitDeadline);

        assertTrue(_revealAs(alice, 9 ether, SALT_A));
        (, uint256 price, uint32 order, , , bool revealed, bool locked) = _bidOf(alice);
        assertEq(price, 9 ether);
        assertEq(order, 1);
        assertTrue(revealed);
        assertFalse(locked);
        assertEq(tender.validReveals(), 1);
        assertEq(tender.lowestPrice(), 9 ether);
    }

    function test_Reveal_Revert_NotCommitted() public {
        vm.warp(commitDeadline);
        vm.prank(dave);
        vm.expectRevert(Tender.NotCommitted.selector);
        tender.reveal(9 ether, SALT_D);
    }

    function test_Reveal_Revert_AlreadyRevealed() public {
        _offer(alice, 9 ether, SALT_A);
        vm.warp(commitDeadline);
        _revealAs(alice, 9 ether, SALT_A);
        vm.prank(alice);
        vm.expectRevert(Tender.AlreadyRevealed.selector);
        tender.reveal(9 ether, SALT_A);
    }

    function test_Reveal_Revert_BeforeWindow() public {
        _offer(alice, 9 ether, SALT_A);
        // 承诺期内调 reveal，状态还不是 REVEALING
        vm.prank(alice);
        vm.expectRevert(Tender.WrongState.selector);
        tender.reveal(9 ether, SALT_A);
    }

    function test_Reveal_BadHash_RecordsFailure() public {
        _offer(alice, 9 ether, SALT_A);
        vm.warp(commitDeadline);

        assertFalse(_revealAs(alice, 8 ether, SALT_A)); // 价格对不上
        (, , , uint8 failCount, , bool revealed, bool locked) = _bidOf(alice);
        assertEq(failCount, 1);
        assertFalse(revealed);
        assertFalse(locked);
        assertEq(tender.validReveals(), 0);
    }

    function test_Reveal_LocksAfterThreeFailures() public {
        _offer(alice, 9 ether, SALT_A);
        vm.warp(commitDeadline);

        _revealAs(alice, 8 ether, SALT_A);
        _revealAs(alice, 7 ether, SALT_A);
        _revealAs(alice, 6 ether, SALT_A);

        (, , , uint8 failCount, , , bool locked) = _bidOf(alice);
        assertEq(failCount, 3);
        assertTrue(locked);

        vm.prank(alice);
        vm.expectRevert(Tender.Locked.selector);
        tender.reveal(9 ether, SALT_A);
    }

    function test_Reveal_Revert_ZeroPrice() public {
        _offer(alice, 9 ether, SALT_A);
        vm.warp(commitDeadline);
        vm.prank(alice);
        vm.expectRevert(Tender.ZeroPrice.selector);
        tender.reveal(0, SALT_A);
    }

    // ---------- S5 定标 ----------

    function test_Finalize_LowestWins() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();

        assertEq(tender.winner(), carol);
        assertEq(tender.winningPrice(), 7.5 ether);
        assertEq(uint8(tender.state()), uint8(Tender.State.AWARDED));
        // 中标人的投标保证金转为履约保证金
        assertEq(escrow.bidBond(carol), 0);
        assertEq(escrow.performanceBond(), BOND);
        assertEq(escrow.performer(), carol);
        // 落选者进可提取余额
        assertEq(escrow.withdrawable(alice), BOND);
        assertEq(escrow.withdrawable(bob), BOND);
    }

    function test_Finalize_Revert_TooEarly() public {
        _threeBidsAndReveal();
        vm.warp(uint256(revealDeadline) - 1);
        vm.prank(tenderer);
        vm.expectRevert(Tender.TooEarly.selector);
        tender.finalize();
    }

    function test_Finalize_Revert_NotAuthorized() public {
        _threeBidsAndReveal();
        vm.prank(alice);
        vm.expectRevert(Tender.NotAuthorized.selector);
        tender.finalize();
    }

    function test_Finalize_AnyoneCanCallAfterGrace() public {
        _threeBidsAndReveal();
        vm.warp(uint256(revealDeadline) + 1 days + 1);
        vm.prank(dave);
        tender.finalize();
        assertEq(tender.winner(), carol);
    }

    function test_Finalize_FewerThanThree_Fails() public {
        _offer(alice, 9 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);
        vm.warp(commitDeadline);
        _revealAs(alice, 9 ether, SALT_A);
        _revealAs(bob, 8 ether, SALT_B);

        vm.warp(uint256(revealDeadline) + 1);
        _finalizeAsTenderer();

        assertEq(uint8(tender.state()), uint8(Tender.State.FAILED));
        assertEq(tender.winner(), address(0));
        assertEq(escrow.withdrawable(alice), BOND);
        assertEq(escrow.withdrawable(bob), BOND);
    }

    function test_Finalize_OverBudget_Fails() public {
        _offer(alice, 20 ether, SALT_A);
        _offer(bob, 18 ether, SALT_B);
        _offer(carol, 15 ether, SALT_C);
        vm.warp(commitDeadline);
        _revealAs(alice, 20 ether, SALT_A);
        _revealAs(bob, 18 ether, SALT_B);
        _revealAs(carol, 15 ether, SALT_C);

        vm.warp(uint256(revealDeadline) + 1);
        _finalizeAsTenderer();

        assertEq(uint8(tender.state()), uint8(Tender.State.FAILED));
        assertEq(tender.validReveals(), 3);
    }

    function test_Finalize_TieBreaksByEarliestReveal() public {
        _offer(alice, 8 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);
        _offer(carol, 9 ether, SALT_C);
        vm.warp(commitDeadline);

        // bob 先揭示，alice 后揭示，同价则 bob 中标
        _revealAs(bob, 8 ether, SALT_B);
        _revealAs(alice, 8 ether, SALT_A);
        _revealAs(carol, 9 ether, SALT_C);

        vm.warp(uint256(revealDeadline) + 1);
        _finalizeAsTenderer();

        assertEq(tender.winner(), bob);
        assertEq(tender.winningPrice(), 8 ether);
    }

    function test_Finalize_UnrevealedBondSlashed() public {
        _offer(alice, 9 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);
        _offer(carol, 7.5 ether, SALT_C);
        _offer(dave, 7 ether, SALT_D); // dave 承诺后不揭示
        vm.warp(commitDeadline);
        _revealAs(alice, 9 ether, SALT_A);
        _revealAs(bob, 8 ether, SALT_B);
        _revealAs(carol, 7.5 ether, SALT_C);

        vm.warp(uint256(revealDeadline) + 1);
        _finalizeAsTenderer();

        // dave 未揭示，保证金被罚没给招标方
        assertEq(escrow.bidBond(dave), 0);
        assertEq(escrow.withdrawable(tenderer), BOND);
        assertEq(escrow.withdrawable(carol), 0); // 中标人的没转成可提取
    }

    // ---------- S6 履约 ----------

    function test_Milestone_FullFlow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();

        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();
        assertEq(uint8(tender.state()), uint8(Tender.State.PERFORMING));
        assertEq(escrow.projectFund(), 7.5 ether);

        uint256 balBefore = carol.balance;

        // 第一期 30% = 2.25
        vm.prank(carol);
        tender.submitMilestone(0, keccak256("deliverable-0"));
        vm.prank(tenderer);
        tender.acceptMilestone(0);
        assertEq(carol.balance - balBefore, 2.25 ether);

        // 第二期 40% = 3.0
        vm.prank(carol);
        tender.submitMilestone(1, keccak256("deliverable-1"));
        vm.prank(tenderer);
        tender.acceptMilestone(1);

        // 第三期 30% = 2.25，最后一期结清余数
        vm.prank(carol);
        tender.submitMilestone(2, keccak256("deliverable-2"));
        vm.prank(tenderer);
        tender.acceptMilestone(2);

        assertEq(uint8(tender.state()), uint8(Tender.State.COMPLETED));
        assertEq(tender.releasedAmount(), 7.5 ether);
        assertEq(escrow.projectFund(), 0);
        // 履约保证金退到中标人可提取余额
        assertEq(escrow.performanceBond(), 0);
        assertEq(escrow.withdrawable(carol), BOND);
        assertEq(address(escrow).balance, escrow.totalLiabilities());
    }

    function test_Fund_Revert_WrongAmount() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        vm.expectRevert(Tender.BadAmount.selector);
        tender.fund{value: 1 ether}();
    }

    function test_Fund_Revert_NotTenderer() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(alice);
        vm.expectRevert(Tender.NotAuthorized.selector);
        tender.fund{value: 7.5 ether}();
    }

    function test_Milestone_Revert_Skip() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        vm.expectRevert(Tender.BadMilestoneOrder.selector);
        tender.submitMilestone(1, keccak256("skip"));
    }

    function test_Milestone_Revert_NotWinner() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(alice);
        vm.expectRevert(Tender.NotWinner.selector);
        tender.submitMilestone(0, keccak256("fake"));
    }

    function test_Milestone_Revert_NotSubmitted() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(tenderer);
        vm.expectRevert(Tender.NotSubmitted.selector);
        tender.acceptMilestone(0);
    }

    // ---------- S7 罚没与撤销 ----------

    function test_SlashPerformance_AfterDeadline() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));

        vm.warp(uint256(deliveryDeadline) + 1);
        tender.slashPerformance();

        assertEq(uint8(tender.state()), uint8(Tender.State.FAILED));
        assertEq(escrow.performanceBond(), 0);
        assertEq(escrow.withdrawable(tenderer), BOND);
    }

    function test_SlashPerformance_Revert_BeforeDeadline() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.expectRevert(Tender.TooEarly.selector);
        tender.slashPerformance();
    }

    function test_Cancel_RefundsAll() public {
        _offer(alice, 9 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);

        vm.prank(tenderer);
        tender.cancel();

        assertEq(uint8(tender.state()), uint8(Tender.State.CANCELLED));
        assertEq(escrow.withdrawable(alice), BOND);
        assertEq(escrow.withdrawable(bob), BOND);
        assertEq(address(escrow).balance, escrow.totalLiabilities());
    }

    // ---------- 招标文件与补遗上链 ----------

    function test_DocHash_IsOnChainAtPublish() public view {
        // 招标文件哈希发布时即写入不可变字段，事后改不了
        assertEq(tender.docHash(), keccak256("tender-doc"));
    }

    function test_AddAddendum_AppendsHash() public {
        vm.prank(tenderer);
        tender.addAddendum(keccak256("q-and-a-1"));
        vm.prank(tenderer);
        tender.addAddendum(keccak256("q-and-a-2"));

        assertEq(tender.addendumCount(), 2);
        assertEq(tender.addenda(0), keccak256("q-and-a-1"));
        assertEq(tender.addenda(1), keccak256("q-and-a-2"));
    }

    function test_AddAddendum_Revert_NotTenderer() public {
        vm.prank(alice);
        vm.expectRevert(Tender.NotAuthorized.selector);
        tender.addAddendum(keccak256("fake"));
    }

    function test_AddAddendum_Revert_AfterBidding() public {
        vm.warp(commitDeadline);
        vm.prank(tenderer);
        vm.expectRevert(Tender.WrongState.selector);
        tender.addAddendum(keccak256("too-late"));
    }

    function test_CreateTender_Revert_EmptyDocHash() public {
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;
        Tender.Config memory cfg = Tender.Config({
            title: "no doc",
            budget: 1 ether,
            commitDeadline: uint64(block.timestamp + 1 hours),
            revealDeadline: uint64(block.timestamp + 2 hours),
            deliveryDeadline: 0,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: bytes32(0)
        });
        vm.prank(tenderer);
        vm.expectRevert(Tender.EmptyHash.selector);
        factory.createTender(cfg);
    }

    // ---------- 揭示开始后不能单方撤销 ----------

    function test_Cancel_SingleSidedBlockedAfterReveal() public {
        _threeBidsAndReveal();
        vm.prank(tenderer);
        vm.expectRevert(Tender.WrongState.selector);
        tender.cancel();
    }

    function test_RequestCancel_Revert_InBidding() public {
        // 公告期本来就允许单方撤销，不需要走补偿 + 监管这条重路径
        vm.prank(tenderer);
        vm.expectRevert(Tender.WrongState.selector);
        tender.requestCancel{value: 1 ether}();
    }

    function test_RequestCancel_Revert_NotTenderer() public {
        _threeBidsAndReveal();
        vm.prank(alice);
        vm.expectRevert(Tender.NotAuthorized.selector);
        tender.requestCancel{value: 10 ether}();
    }

    function test_RequestCancel_Revert_InsufficientCompensation() public {
        _threeBidsAndReveal();
        assertEq(tender.requiredCompensation(), 3 * BOND);

        vm.prank(tenderer);
        vm.expectRevert(Tender.InsufficientCompensation.selector);
        tender.requestCancel{value: 2 * BOND}();
    }

    function test_CancelRequested_DoesNotChangeStateUntilApproved() public {
        _threeBidsAndReveal();
        vm.prank(tenderer);
        tender.requestCancel{value: 3 * BOND}();

        // 交了补偿金也只是提了申请，监管没批之前项目照旧
        assertTrue(tender.cancelRequested());
        assertEq(uint8(tender.currentState()), uint8(Tender.State.REVEALING));
    }

    function test_ApproveCancel_PaysEveryRevealedBidder() public {
        _threeBidsAndReveal();
        vm.prank(tenderer);
        tender.requestCancel{value: 3 * BOND}();

        _regulatorCall(abi.encodeCall(Tender.approveCancel, ()), "approve cancel");

        assertEq(uint8(tender.state()), uint8(Tender.State.CANCELLED));
        // 三个已揭示的投标人：保证金退回 + 一份等额补偿
        assertEq(escrow.withdrawable(alice), 2 * BOND);
        assertEq(escrow.withdrawable(bob), 2 * BOND);
        assertEq(escrow.withdrawable(carol), 2 * BOND);
        // 招标方多交的部分退回
        assertEq(escrow.compensationPool(), 0);
        assertEq(address(escrow).balance, escrow.totalLiabilities());
    }

    function test_ApproveCancel_Revert_NotRegulator() public {
        _threeBidsAndReveal();
        vm.prank(tenderer);
        tender.requestCancel{value: 3 * BOND}();

        // 招标方自己批自己的撤销申请，不行
        vm.prank(tenderer);
        vm.expectRevert(Tender.NotRegulator.selector);
        tender.approveCancel();
    }

    function test_ApproveCancel_Revert_NoRequest() public {
        _threeBidsAndReveal();
        bytes memory data = abi.encodeCall(Tender.approveCancel, ());
        vm.prank(owners[0]);
        uint256 id = ms.submit(address(tender), 0, data, "approve cancel");
        vm.prank(owners[1]);
        ms.confirm(id);

        // 多签执行时会带上真实 revert 原因（WrongState），整笔失败
        vm.expectRevert(Multisig.CallFailed.selector);
        ms.execute(id);
    }

    function test_RejectCancel_ReturnsPoolToTenderer() public {
        _threeBidsAndReveal();
        vm.prank(tenderer);
        tender.requestCancel{value: 3 * BOND}();

        _regulatorCall(abi.encodeCall(Tender.rejectCancel, ()), "reject cancel");

        assertFalse(tender.cancelRequested());
        assertEq(uint8(tender.currentState()), uint8(Tender.State.REVEALING));
        // 补偿金全额退回招标方可提取余额
        assertEq(escrow.withdrawable(tenderer), 3 * BOND);
        assertEq(escrow.compensationPool(), 0);
    }

    // ---------- fund 逾期：任何人可解约，保证金退回中标方 ----------

    function test_Fund_Revert_AfterWindow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();

        vm.warp(uint256(tender.fundDeadline()) + 1);
        vm.prank(tenderer);
        vm.expectRevert(Tender.TooLate.selector);
        tender.fund{value: 7.5 ether}();
    }

    function test_AbortUnfunded_ReturnsBondToWinner() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        assertEq(escrow.performanceBond(), BOND);

        vm.warp(uint256(tender.fundDeadline()) + 1);
        vm.prank(dave); // 谁都能催，不只是招标方或中标方
        tender.abortUnfunded();

        assertEq(uint8(tender.state()), uint8(Tender.State.FAILED));
        assertEq(escrow.performanceBond(), 0);
        // 履约保证金退回中标方，不是罚没给招标方
        assertEq(escrow.withdrawable(carol), BOND);
        assertEq(address(escrow).balance, escrow.totalLiabilities());
    }

    function test_AbortUnfunded_Revert_BeforeWindow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();

        vm.expectRevert(Tender.FundWindowOpen.selector);
        tender.abortUnfunded();
    }

    // ---------- 验收逾期：中标方自行提款 ----------

    function test_ClaimOverdue_PaysWinnerAfterWindow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));

        vm.warp(block.timestamp + 7 days + 1);
        uint256 before = carol.balance;
        vm.prank(carol);
        tender.claimOverdue(0);

        assertEq(carol.balance - before, 2.25 ether);
        assertEq(tender.currentMilestone(), 1);
        assertEq(uint8(tender.state()), uint8(Tender.State.PERFORMING));
    }

    function test_ClaimOverdue_Revert_WithinWindow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));

        vm.warp(block.timestamp + 6 days);
        vm.prank(carol);
        vm.expectRevert(Tender.AcceptWindowOpen.selector);
        tender.claimOverdue(0);
    }

    function test_ClaimOverdue_Revert_NotWinner() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();
        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));

        vm.warp(block.timestamp + 8 days);
        vm.prank(alice);
        vm.expectRevert(Tender.NotWinner.selector);
        tender.claimOverdue(0);
    }

    function test_AcceptMilestone_StillWorksInsideWindow() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));

        vm.warp(block.timestamp + 3 days);
        uint256 before = carol.balance;
        vm.prank(tenderer);
        tender.acceptMilestone(0);
        assertEq(carol.balance - before, 2.25 ether);
    }

    // ---------- 拉取式退款 ----------

    function test_Withdraw_WorksForNormalBidder() public {
        _threeBidsAndReveal();
        _finalizeAsTenderer();

        uint256 before = alice.balance;
        vm.prank(alice);
        escrow.withdraw();
        assertEq(alice.balance - before, BOND);
        assertEq(escrow.withdrawable(alice), 0);
    }

    function test_Withdraw_Revert_NothingToWithdraw() public {
        vm.prank(dave);
        vm.expectRevert(Escrow.NoFunds.selector);
        escrow.withdraw();
    }

    /// @notice 关键用例：一家拒收以太的合约投标方，不会拖累别人的退款。
    ///         如果把 _settleLosingBonds 写成循环 push 转账，finalize 会直接 revert
    function test_PullRefund_RejectingBidderDoesNotBlockOthers() public {
        RejectEtherBidder rejector = new RejectEtherBidder();
        vm.deal(address(rejector), 10 ether);

        _offer(alice, 8.5 ether, SALT_A);
        _offer(bob, 8 ether, SALT_B);
        // rejector 报价最高，注定落选；它的 receive 是 revert 的
        bytes32 h = tender.commitHashOf(9 ether, SALT_C, address(rejector));
        rejector.bid{value: BOND}(tender, h);

        vm.warp(commitDeadline);
        _revealAs(alice, 8.5 ether, SALT_A);
        _revealAs(bob, 8 ether, SALT_B);
        rejector.doReveal(tender, 9 ether, SALT_C);

        vm.warp(uint256(revealDeadline) + 1);
        _finalizeAsTenderer(); // 若用 push 循环退款，这一行会 revert
        assertEq(tender.winner(), bob);

        // 落选的正常投标方照常取款，一分不少
        uint256 before = alice.balance;
        vm.prank(alice);
        escrow.withdraw();
        assertEq(alice.balance - before, BOND);
    }

    // ---------- 模糊测试 ----------

    function testFuzz_CommitReveal_RoundTrip(uint256 price, bytes32 salt) public {
        price = bound(price, 1, 1_000 ether);

        bytes32 h = tender.commitHashOf(price, salt, alice);
        vm.prank(alice);
        tender.commit{value: BOND}(h);

        vm.warp(commitDeadline);
        vm.prank(alice);
        assertTrue(tender.reveal(price, salt));

        (, uint256 storedPrice, , , , bool revealed, ) = _bidOf(alice);
        assertEq(storedPrice, price);
        assertTrue(revealed);
        assertEq(tender.validReveals(), 1);
    }

    function testFuzz_WrongSalt_AlwaysFails(uint256 price, bytes32 s1, bytes32 s2) public {
        vm.assume(s1 != s2);
        price = bound(price, 1, 1_000 ether);

        bytes32 h = tender.commitHashOf(price, s1, alice);
        vm.prank(alice);
        tender.commit{value: BOND}(h);

        vm.warp(commitDeadline);
        vm.prank(alice);
        assertFalse(tender.reveal(price, s2));
        assertEq(tender.validReveals(), 0);
    }

    function testFuzz_BondScalesWithBudget(uint256 budget) public {
        budget = bound(budget, 0.01 ether, 1_000 ether);
        uint16[] memory bps = new uint16[](1);
        bps[0] = 10000;

        Tender.Config memory cfg = Tender.Config({
            title: "fuzz",
            budget: budget,
            commitDeadline: uint64(block.timestamp + 1 hours),
            revealDeadline: uint64(block.timestamp + 2 hours),
            deliveryDeadline: 0,
            bidBondBps: BID_BOND_BPS,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc")
        });
        vm.prank(tenderer);
        Tender t = Tender(factory.createTender(cfg));

        assertEq(t.bidBondAmount(), (budget * BID_BOND_BPS) / 10000);
        assertLe(t.bidBondAmount(), budget);
    }

    /// @notice 全流程走完，托管合约的余额必须恰好等于所有负债之和
    function test_EscrowAlwaysSolvent() public {
        _threeBidsAndReveal();
        assertEq(address(escrow).balance, escrow.totalLiabilities());

        _finalizeAsTenderer();
        assertEq(address(escrow).balance, escrow.totalLiabilities());

        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();
        assertEq(address(escrow).balance, escrow.totalLiabilities());

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));
        vm.prank(tenderer);
        tender.acceptMilestone(0);
        assertEq(address(escrow).balance, escrow.totalLiabilities());

        vm.prank(alice);
        escrow.withdraw();
        assertEq(address(escrow).balance, escrow.totalLiabilities());
    }

    // ---------- gas 记录（不参与断言，跑 -vv 可看）----------

    function test_Gas_Report() public {
        // 三家先全部承诺，再统一进入揭示期
        bytes32 hA = tender.commitHashOf(9 ether, SALT_A, alice);
        vm.prank(alice);
        uint256 g0 = gasleft();
        tender.commit{value: BOND}(hA);
        uint256 gasCommit = g0 - gasleft();

        _offer(bob, 8 ether, SALT_B);
        _offer(carol, 7.5 ether, SALT_C);

        vm.warp(commitDeadline);

        vm.prank(alice);
        uint256 g1 = gasleft();
        tender.reveal(9 ether, SALT_A);
        uint256 gasReveal = g1 - gasleft();

        _revealAs(bob, 8 ether, SALT_B);
        _revealAs(carol, 7.5 ether, SALT_C);

        vm.warp(uint256(revealDeadline) + 1);

        uint256 g2 = gasleft();
        _finalizeAsTenderer();
        uint256 gasFinalize = g2 - gasleft();

        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();

        vm.prank(carol);
        tender.submitMilestone(0, keccak256("d0"));
        vm.prank(tenderer);
        uint256 g3 = gasleft();
        tender.acceptMilestone(0);
        uint256 gasRelease = g3 - gasleft();

        console2.log("gas commit (1 bidder)   :", gasCommit);
        console2.log("gas reveal (1 bidder)   :", gasReveal);
        console2.log("gas finalize (3 bids)   :", gasFinalize);
        console2.log("gas release milestone   :", gasRelease);
    }

    // ---------- 解构辅助 ----------

    function _bidOf(address who)
        internal
        view
        returns (bytes32 commitment, uint256 price, uint32 order, uint8 failCount, bool committed, bool revealed, bool locked)
    {
        (commitment, price, order, failCount, committed, revealed, locked) = tender.bids(who);
    }
}
