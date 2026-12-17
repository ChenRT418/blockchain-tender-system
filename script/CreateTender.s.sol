// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script} from "forge-std/Script.sol";
import {console2} from "forge-std/console2.sol";
import {Tender} from "../src/Tender.sol";
import {TenderFactory} from "../src/TenderFactory.sol";

/// @notice 在已部署的工厂上创建一个招标项目（真实广播）。
///         用法：FACTORY=0x... PRIVATE_KEY=0x... forge script script/CreateTender.s.sol --rpc-url ... --broadcast
contract CreateTender is Script {
    function run() external returns (address tender) {
        address factoryAddr = vm.envAddress("FACTORY");
        uint256 pk = vm.envUint("PRIVATE_KEY");

        uint16[] memory bps = new uint16[](3);
        bps[0] = 3000;
        bps[1] = 4000;
        bps[2] = 3000;

        // 演示用短窗口：承诺 5 分钟、揭示 10 分钟、交付 30 天
        uint64 commitDeadline = uint64(block.timestamp + 300);
        uint64 revealDeadline = uint64(block.timestamp + 600);
        uint64 deliveryDeadline = uint64(block.timestamp + 30 days);

        Tender.Config memory cfg = Tender.Config({
            title: "Onchain Demo",
            budget: 10 ether,
            commitDeadline: commitDeadline,
            revealDeadline: revealDeadline,
            deliveryDeadline: deliveryDeadline,
            bidBondBps: 500,
            milestoneBps: bps,
            requireRegistry: false,
            docHash: keccak256("tender-doc-main.pdf")
        });

        vm.startBroadcast(pk);
        tender = TenderFactory(factoryAddr).createTender(cfg);
        vm.stopBroadcast();

        console2.log("tender         :", tender);
        console2.log("commitDeadline :", commitDeadline);
        console2.log("revealDeadline :", revealDeadline);
    }
}
