// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script} from "forge-std/Script.sol";
import {console2} from "forge-std/console2.sol";
import {BidderRegistry} from "../src/BidderRegistry.sol";
import {TenderFactory} from "../src/TenderFactory.sol";
import {Dispute} from "../src/Dispute.sol";
import {Multisig} from "../src/Multisig.sol";

/// @notice 真实部署到本地 anvil（或任意 EVM 链）。
///         用法：forge script script/Deploy.s.sol --rpc-url http://127.0.0.1:8545 --broadcast
///
/// 部署顺序：先造多签，再把多签地址塞进 registry.admin / dispute.arbiter / factory.regulator。
/// 于是"批准资质""裁决争议""批准撤销"三件事都不是一个人能拍的，而是 2/3 的提案。
contract Deploy is Script {
    // anvil 默认账户 6/7/8：三名监管委员，组成 2/3 多签。
    // 特意不选招标方与投标方的账户，避免"自己审自己"。
    address constant OWNER_A = 0x976EA74026E726554dB657fA54763abd0C3a0aa9;
    address constant OWNER_B = 0x14dC79964da2C08b23698B3D3cc7Ca32193d9955;
    address constant OWNER_C = 0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f;

    function run()
        external
        returns (Multisig ms, BidderRegistry registry, TenderFactory factory, Dispute dispute)
    {
        uint256 pk = vm.envOr("PRIVATE_KEY", uint256(0xREPLACE_WITH_LOCAL_ANVIL_PRIVATE_KEY));

        address[] memory owners = new address[](3);
        owners[0] = OWNER_A;
        owners[1] = OWNER_B;
        owners[2] = OWNER_C;

        vm.startBroadcast(pk);
        ms = new Multisig(owners, 2);
        registry = new BidderRegistry(address(ms));
        dispute = new Dispute(address(ms));
        factory = new TenderFactory(address(registry), address(ms));
        vm.stopBroadcast();

        console2.log("Multisig       :", address(ms));
        console2.log("BidderRegistry :", address(registry));
        console2.log("Dispute        :", address(dispute));
        console2.log("TenderFactory  :", address(factory));
        console2.log("deployer       :", vm.addr(pk));
        console2.log("threshold      :", ms.threshold());
    }
}
