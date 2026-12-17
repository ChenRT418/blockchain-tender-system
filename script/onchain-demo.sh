#!/usr/bin/env bash
# 在本地 anvil 上跑一遍完整招投标流程（真实交易，非模拟）
# 用法：bash script/onchain-demo.sh
set -euo pipefail

export PATH="${HOME}/.foundry/bin:$PATH"

RPC="${RPC:-http://127.0.0.1:8545}"
FACTORY="${FACTORY:-0xe7f1725E7734CE288F8367e1Bb143E90bb3F0512}"

# anvil 默认账户
PK0="${ANVIL_KEY_0:?Set ANVIL_KEY_0 to a local anvil private key}" # deployer/regulator
PK1="${ANVIL_KEY_1:?Set ANVIL_KEY_1}" # tenderer
PK2="${ANVIL_KEY_2:?Set ANVIL_KEY_2}" # bidder A
PK3="${ANVIL_KEY_3:?Set ANVIL_KEY_3}" # bidder B
PK4="${ANVIL_KEY_4:?Set ANVIL_KEY_4}" # bidder C

A1=$(cast wallet address --private-key $PK1)
A2=$(cast wallet address --private-key $PK2)
A3=$(cast wallet address --private-key $PK3)
A4=$(cast wallet address --private-key $PK4)

SALT_A=$(cast keccak "salt-a")
SALT_B=$(cast keccak "salt-b")
SALT_C=$(cast keccak "salt-c")

say() { echo; echo "===== $* ====="; }

say "0. chain check"
cast chain-id --rpc-url $RPC

say "1. create tender (S1) as $A1"
OUT=$(FACTORY=$FACTORY PRIVATE_KEY=$PK1 forge script script/CreateTender.s.sol --rpc-url $RPC --broadcast 2>&1)
TENDER=$(echo "$OUT" | grep 'tender         :' | sed 's/.*: *//' | tr -d '\r')
echo "tender = $TENDER"
if [ -z "$TENDER" ] || [ "$TENDER" = "0x0000000000000000000000000000000000000000" ]; then
  echo "创建失败，输出如下："; echo "$OUT" | tail -20; exit 1
fi

cast call $TENDER "budget()(uint256)" --rpc-url $RPC
cast call $TENDER "bidBondAmount()(uint256)" --rpc-url $RPC

commit_one() {
  local pk=$1 price=$2 salt=$3 who=$4
  local h
  h=$(cast keccak "$(cast abi-encode "f(uint256,bytes32,address,uint256,address)" "$price" "$salt" "$who" 31337 "$TENDER")")
  cast send $TENDER "commit(bytes32)" "$h" --value 0.5ether --private-key $pk --rpc-url $RPC > /dev/null
  echo "  commit $who price=$price hash=$h"
}

say "2. commit (S3) - price only exists as hash on chain"
commit_one $PK2 9000000000000000000 $SALT_A $A2
commit_one $PK3 8000000000000000000 $SALT_B $A3
commit_one $PK4 7500000000000000000 $SALT_C $A4
cast call $TENDER "bidderCount()(uint256)" --rpc-url $RPC
echo -n "escrow balance: "; cast balance "$(cast call $TENDER "escrow()(address)" --rpc-url $RPC)" --rpc-url $RPC

say "3. fast forward past commit deadline"
cast rpc evm_increaseTime 301 --rpc-url $RPC > /dev/null
cast rpc evm_mine --rpc-url $RPC > /dev/null
cast call $TENDER "currentState()(uint8)" --rpc-url $RPC

reveal_one() {
  local pk=$1 price=$2 salt=$3 who=$4
  cast send $TENDER "reveal(uint256,bytes32)" "$price" "$salt" --private-key $pk --rpc-url $RPC > /dev/null
  echo "  reveal $who price=$price"
}

say "4. reveal (S4)"
reveal_one $PK2 9000000000000000000 $SALT_A $A2
reveal_one $PK3 8000000000000000000 $SALT_B $A3
reveal_one $PK4 7500000000000000000 $SALT_C $A4
cast call $TENDER "validReveals()(uint256)" --rpc-url $RPC
cast call $TENDER "lowestPrice()(uint256)" --rpc-url $RPC

say "5. fast forward past reveal deadline and finalize (S5)"
cast rpc evm_increaseTime 400 --rpc-url $RPC > /dev/null
cast rpc evm_mine --rpc-url $RPC > /dev/null
cast send $TENDER "finalize()" --private-key $PK1 --rpc-url $RPC > /dev/null
cast call $TENDER "state()(uint8)" --rpc-url $RPC
cast call $TENDER "winner()(address)" --rpc-url $RPC
cast call $TENDER "winningPrice()(uint256)" --rpc-url $RPC

say "6. fund project (S6)"
cast send $TENDER "fund()" --value 7.5ether --private-key $PK1 --rpc-url $RPC > /dev/null
cast call $TENDER "state()(uint8)" --rpc-url $RPC

say "7. three milestones"
for i in 0 1 2; do
  H=$(cast keccak "deliverable-$i")
  cast send $TENDER "submitMilestone(uint256,bytes32)" $i "$H" --private-key $PK4 --rpc-url $RPC > /dev/null
  cast send $TENDER "acceptMilestone(uint256)" $i --private-key $PK1 --rpc-url $RPC > /dev/null
  echo "  milestone $i released"
done

say "8. final state (S7)"
echo -n "state            : "; cast call $TENDER "state()(uint8)" --rpc-url $RPC
echo -n "releasedAmount   : "; cast call $TENDER "releasedAmount()(uint256)" --rpc-url $RPC
ESCROW=$(cast call $TENDER "escrow()(address)" --rpc-url $RPC)
echo -n "escrow balance   : "; cast balance "$ESCROW" --rpc-url $RPC
echo -n "escrow liabilities: "; cast call "$ESCROW" "totalLiabilities()(uint256)" --rpc-url $RPC
echo -n "winner C balance : "; cast balance $A4 --rpc-url $RPC

echo
echo "DONE. state 5 = COMPLETED"
