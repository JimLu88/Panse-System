"""Approved Feishu physical tables and explicitly owned formula operands."""
from app.services.unified_finance_feishu import RESULT_FIELDS, field

META=[field('内容/订单'),field('记录编号'),field('批次'),field('月份'),field('订单编号'),field('组件编号'),field('分类'),field('详情')]
def numeric(*names):
    return [field(n,2,formatter='0') for n in names]

SPECIAL={
    'calculation_16':META+[field('日期'),field('账户'),field('流水编号'),field('收支类型'),field('资金状态'),field('收支方向'),field('原件状态')]+numeric('原流水分','流水时码','前笔余额分','本笔余额分')+[field('原件依据')],
    'calculation_19':META+[field(x) for x in ('起点','终点','账户','核对状态')]+numeric('起点时码','终点时码','期初分','期末分','可比'),
    'calculation_18':META+[field('库存组'),field('类别')]+numeric('有依据'),
    'calculation_17':META+[field('核对状态')]+numeric('利润可核','有流水依据'),
    'calculation_15':META,
    'calculation_14':META,
    'calculation_13':META,
    'calculation_12':META,
    'calculation_11':META,
    'foundation_25':META+[field('分类组'),field('原流水号'),field('付款月份'),field('处理结果')]+numeric('待核金额分','金额已知'),
    'calculation_10':META+[field('分类组'),field('计算方式')]+numeric('预估已知','实际已知','替换已知','费用已知','待核已知','风险已知'),
    'control_07':list({f['field_name']:f for f in META+RESULT_FIELDS+[field('计算方式')]}.values()),
    'foundation_19':META,
    'foundation_20':META,
    'foundation_04':META+numeric('原收入分'),
    'foundation_06':META+numeric('退款分'),
    'foundation_13':META+[field('覆盖编号')]+numeric('实际分'),
    'foundation_12':META+numeric('付款分'),
    'foundation_21':META+numeric('净到账分','实扣费用分','到账已核','扣费已核'),
    'foundation_14':META+[field('预算编号'),field('事件类型')]+numeric('事件金额分'),
    'calculation_01':META+[field('你的备注')]+numeric('开始','数量','总数量','总预估分','原预估分','保守分','分子','分母','固定分摊','末月','完结','有预估'),
    'calculation_02':META,
    'calculation_03':META,
    'calculation_04':META,
    'calculation_05':META+[field('截至日期'),field('账户性质')]+numeric('余额分','可用分','余额已知','可用已知','同日真实现金'),
    'calculation_06':META+[field('类型')]+numeric('预付已扣','费用已知','实付已知','应收已知','待退已知'),
    'calculation_07':META+numeric('数量','单价分','金额已知'),
    'calculation_08':META+[field('预算编号')]+numeric('预算分','已发放分','退回分','预留分'),
    'calculation_09':META,
}
MONTH_FIELDS=[field('月份'),field('收入',2,formatter='0.00'),field('订单成本',2,formatter='0.00'),
    field('期间费用',2,formatter='0.00'),field('房租',2,formatter='0.00'),
    field('常规核算利润',2,formatter='0.00'),field('未备注待核支出',2,formatter='0.00'),
    field('最保守利润',2,formatter='0.00'),field('利润',2,formatter='0.00'),
    field('待核异常笔数',2,formatter='0'),
    field('你的备注'),field('记录编号'),field('批次'),field('详情')]
from app.services.unified_finance_cost_tables import TABLES as COST_TABLES, MONEY as COST_MONEY
for _key in COST_TABLES:
    SPECIAL[_key] = META + [field(n) for n in ('计算行编号','费用项目','覆盖范围','覆盖依据')] + numeric(*(n+'已知' for n in COST_MONEY))

def physical_specs(catalog):
    result=[]
    for spec in catalog['tables']+catalog['support_tables']:
        key=spec['table_key']
        fields=SPECIAL.get(key,MONTH_FIELDS if spec.get('dataset')=='months' else RESULT_FIELDS)
        result.append({'key':key,'name':spec['name'],'base_key':spec['base_key'],'fields':fields,
                       'previous_names':list(spec.get('previous_names',[]))})
    # One clear entry page for each result grouping; compute/control stay central.
    for key in ['finance_results','business_sources','tools_status']:
        result.append({'key':key+'_directory','name':'00 页面目录与当前版本','base_key':key,'fields':RESULT_FIELDS})
    return result
