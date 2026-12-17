"""状态与事件的展示文案，前后端共用一套口径。"""

STATE_LABEL = {
    0: "草稿",
    1: "公告中",
    2: "揭示中",
    3: "已定标",
    4: "履约中",
    5: "已完成",
    6: "已流标",
    7: "已撤销",
}

# 五色徽章：BIDDING / REVEALING / AWARDED / PERFORMING / COMPLETED
STATE_CLASS = {
    0: "gray",
    1: "blue",
    2: "amber",
    3: "violet",
    4: "teal",
    5: "green",
    6: "red",
    7: "gray",
}


def label_of(state: int, aborted: bool = False) -> str:
    """状态文案。合约里「逾期未存项目款解约」与「流标」共用 FAILED，
    但一个是没选出中标人、一个是选出来了却没给钱，页面上要分开说。"""
    if state == 6 and aborted:
        return "已解约（未存项目款）"
    return STATE_LABEL.get(state, "未知")

EVENT_LABEL = {
    "TenderCreated": "立项",
    "AddendumAdded": "澄清补遗存证",
    "Committed": "密封承诺",
    "Revealed": "开标揭示",
    "Finalized": "定标",
    "Funded": "存入项目款",
    "MilestoneSubmitted": "提交交付物",
    "MilestoneReleased": "验收放款",
    "BondSlashed": "保证金罚没",
    "BondRefunded": "保证金退还",
    "PerformanceSlashed": "履约违约罚没",
    "Cancelled": "项目撤销",
    "CancelRequested": "撤销申请（附补偿金）",
    "CancelApproved": "监管批准撤销",
    "CancelRejected": "监管驳回撤销",
    "Unfunded": "逾期未存项目款解约",
    "Withdrawn": "提取余额",
    "BidBondDeposited": "缴纳投标保证金",
    "ConvertedToPerformanceBond": "转为履约保证金",
    "ProjectFunded": "项目款到账",
    "CompensationDeposited": "存入撤销补偿金",
    "CompensationPaid": "发放撤销补偿",
    "CompensationRefunded": "退回补偿金",
    "Applied": "提交资质申请",
    "Approved": "资质审核通过",
    "Rejected": "资质申请驳回",
    "StatusChanged": "资质状态变更",
    "ProposalCreated": "多签提案",
    "Confirmed": "多签确认",
    "Executed": "多签执行",
    "ThresholdChanged": "多签阈值",
    "CaseFiled": "争议立案",
    "EvidenceSubmitted": "提交证据",
    "Ruled": "争议裁决",
}

BOND_LABEL = {
    "locked": "锁定中",
    "converted": "已转履约",
    "refunded": "已退还",
    "slashed": "已罚没",
}

# 资质状态机：与 BidderRegistry.Status 同号，只有 Active 能投标
REGISTRY_LABEL = {
    0: "未申请",
    1: "待审核",
    2: "正常",
    3: "已暂停",
    4: "已注销",
}
REGISTRY_CLASS = {
    0: "gray",
    1: "amber",
    2: "green",
    3: "red",
    4: "gray",
}

PAYMENT_LABEL = {
    "milestone": "里程碑放款",
    "bond_refund": "保证金退还",
    "bond_slash": "投标保证金罚没",
    "performance_slash": "履约保证金罚没",
    "compensation": "撤销补偿",
    "compensation_refund": "补偿金退回",
    "withdraw": "提取余额",
}
