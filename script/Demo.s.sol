// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script} from "forge-std/Script.sol";
import {console2} from "forge-std/console2.sol";
import {Tender} from "../src/Tender.sol";
import {TenderFactory} from "../src/TenderFactory.sol";
import {Escrow} from "../src/Escrow.sol";
import {BidderRegistry} from "../src/BidderRegistry.sol";

/// @notice 本地模拟完整业务流程（S1~S7），不做广播。
///         用法：forge script script/Demo.s.sol
///         它用 vm.warp 快进时间，因此几秒内就能看完一个三周的招标周期。
contract Demo is Script {
    BidderRegistry internal registry;
    TenderFactory internal factory;
    Tender internal tender;
    Escrow internal escrow;

    // 新版 foundry 不允许脚本合约依赖 address(this)（脚本地址是临时的），
    // 所以管理员/监管用一个固定的占位地址，真实部署时再换成多签。
    address internal constant ADMIN = address(0x4D4D1);
    address internal tenderer = address(0xA11CE);
    address internal alice = address(0xB0B);
    address internal bob = address(0xCA401);
    address internal carol = address(0xDA7E);

    uint256 internal constant BUDGET = 10 ether;
    bytes32 internal constant SALT_A = keccak256("salt-a");
    bytes32 internal constant SALT_B = keccak256("salt-b");
    bytes32 internal constant SALT_C = keccak256("salt-c");

    function run() external {
        // 本地模拟：给四个角色发测试币（真实链上由钱包自己持有）
        vm.deal(tenderer, 100 ether);
        vm.deal(alice, 100 ether);
        vm.deal(bob, 100 ether);
        vm.deal(carol, 100 ether);

        uint64 commitDeadline = uint64(block.timestamp + 3 days);
        uint64 revealDeadline = uint64(block.timestamp + 5 days);
        uint64 deliveryDeadline = uint64(block.timestamp + 30 days);

        _banner("S0  deploy");
        registry = new BidderRegistry(ADMIN);
        factory = new TenderFactory(address(registry), ADMIN);
        console2.log("BidderRegistry :", address(registry));
        console2.log("TenderFactory  :", address(factory));

        _banner("S1  create tender");
        uint16[] memory bps = new uint16[](3);
        bps[0] = 3000;
        bps[1] = 4000;
        bps[2] = 3000;

        Tender.Config memory cfg = Tender.Config({
            title: "Demo Tender",
            budget: BUDGET,
            commitDeadline: commitDeadline,
            revealDeadline: revealDeadline,
            deliveryDeadline: deliveryDeadline,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("demo-tender-doc")
        });

        vm.prank(tenderer);
        tender = Tender(factory.createTender(cfg));
        escrow = tender.escrow();
        console2.log("Tender         :", address(tender));
        console2.log("Escrow         :", address(escrow));
        console2.log("budget (wei)   :", BUDGET);
        console2.log("bid bond (wei) :", tender.bidBondAmount());

        _banner("S3  commit (price hidden on-chain)");
        _commit(alice, 9 ether, SALT_A);
        _commit(bob, 8 ether, SALT_B);
        _commit(carol, 7.5 ether, SALT_C);
        console2.log("committed bidders:", tender.bidderCount());
        console2.log("escrow balance   :", address(escrow).balance);

        _banner("S4  reveal");
        vm.warp(commitDeadline);
        _reveal(alice, 9 ether, SALT_A);
        _reveal(bob, 8 ether, SALT_B);
        _reveal(carol, 7.5 ether, SALT_C);
        console2.log("valid reveals    :", tender.validReveals());
        console2.log("lowest price     :", tender.lowestPrice());

        _banner("S5  finalize");
        vm.warp(uint256(revealDeadline) + 1);
        vm.prank(tenderer);
        tender.finalize();
        console2.log("winner           :", tender.winner());
        console2.log("winning price    :", tender.winningPrice());
        console2.log("performance bond :", escrow.performanceBond());
        console2.log("loser withdrawable (each):", escrow.withdrawable(alice));

        _banner("S6  fund + milestones");
        vm.prank(tenderer);
        tender.fund{value: 7.5 ether}();
        console2.log("state            :", uint8(tender.state()));

        uint256 before = carol.balance;
        for (uint256 i; i < 3; ++i) {
            vm.prank(carol);
            tender.submitMilestone(i, keccak256(abi.encode("deliverable", i)));
            vm.prank(tenderer);
            tender.acceptMilestone(i);
            console2.log("milestone released:", i);
        }

        _banner("S7  settle");
        console2.log("state            :", uint8(tender.state()));
        console2.log("released total   :", tender.releasedAmount());
        console2.log("carol received   :", carol.balance - before);
        console2.log("escrow balance   :", address(escrow).balance);
        console2.log("escrow liabilities:", escrow.totalLiabilities());

        require(address(escrow).balance == escrow.totalLiabilities(), "escrow not solvent");
        console2.log("");
        console2.log("OK: escrow balance == total liabilities");
    }

    function _commit(address who, uint256 price, bytes32 salt) internal {
        // 注意顺序：所有外部调用必须放在 vm.prank 之前，否则 prank 会被第一个调用消耗掉
        bytes32 h = tender.commitHashOf(price, salt, who);
        uint256 bond = tender.bidBondAmount();
        vm.prank(who);
        tender.commit{value: bond}(h);
    }

    function _reveal(address who, uint256 price, bytes32 salt) internal {
        vm.prank(who);
        bool ok = tender.reveal(price, salt);
        require(ok, "reveal failed");
    }

    function _banner(string memory text) internal view {
        console2.log("");
        console2.log("--------------------------------------------------");
        console2.log(text);
        console2.log("--------------------------------------------------");
    }
}
