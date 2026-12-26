# -*- coding: utf-8 -*-
"""
PTrade 场内 ETF 配对挂单量化交易策略
================================================
(由 QMT/xtquant 版本改写为 PTrade 事件驱动框架版本)

策略说明
--------
标的: 513180.SS (恒生科技ETF, 跨境ETF, 支持 T+0)
      注意: PTrade 上交所后缀为 .SS (QMT 用 .SH), 深交所为 .SZ。
前提: 启动前账户已手动持有 >= 20000 股底仓。

循环逻辑 (与原 QMT 版本保持一致):
  1. 取最新价 P, 同时挂一对单:
       买单: 价格 = P - 0.001, 数量 = 20000
       卖单: 价格 = P + 0.001, 数量 = 20000
  2. 每 5 分钟轮询(run_interval)这对单的成交状态。
  3. 两个单都【全部成交】 -> 用最新价开启下一轮。
  4. 连续 4 个 5 分钟(20分钟)后仍只有一个成交:
       撤掉那个未成交单, 按新价补挂缺失方向的单(已成交方不动)。
  5. 任何时刻最多只有一个在场买单 + 一个在场卖单。
  6. run_interval 仅在连续竞价时段触发(09:30-11:30, 13:00-15:00),
     天然满足"仅交易时段挂单/撤单"的要求; 另加时间兜底判断。
  7. 启动/每日盘前从账户恢复状态: 扫描本标的仍未了结的买/卖委托,
     按方向(买/卖)认领回来接着管理, 避免重启后重复下单。

PTrade 运行方式
--------------
- 本文件整体贴入 PTrade 策略编辑器, 策略跑在【券商服务器】上, 无需自己开机。
- 必须实现的框架入口函数: initialize / handle_data (框架强制要求存在)。
- 主逻辑挂在 run_interval 定时器上, 每 5 分钟执行一次 poll_once。

需按券商 PTrade 版本核对的点(已在代码中用 [核对] 标注):
  - 下单接口 order() 的参数与返回值(order_id)。
  - 撤单接口 cancel_order() 接受的参数(order_id 还是 order 对象)。
  - 委托/持仓对象的字段名(amount / filled / status / enable_amount 等)。
  - get_snapshot() 返回的最新价字段名。
"""

import datetime


# ============== 用户配置区 ==============
SECURITY = "513180.SS"          # 标的代码 (PTrade 上交所用 .SS)
VOLUME = 20000                   # 每次买/卖固定数量(股)
PRICE_OFFSET = 0.001             # 买价下浮 / 卖价上浮 的偏移量(元)
POLL_INTERVAL = 5 * 60           # 轮询间隔(秒), 5 分钟
MAX_WAIT_ROUNDS = 4              # 只成交一半时, 最多等待的轮数(4 个 5 分钟)
# =======================================


def log(msg):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print("[%s] %s" % (now, msg))


# ---------------- 框架入口函数 ----------------
def initialize(context):
    """策略初始化, 只在策略启动时执行一次。"""
    # 设置标的池
    set_universe(SECURITY)

    # 全局状态(保存在 g 上, PTrade 的全局对象)
    g.security = SECURITY
    g.buy_order_id = None       # 当前在场买单 id, None 表示该方向无在场单
    g.sell_order_id = None      # 当前在场卖单 id
    g.wait_rounds = 0           # 只成交一半时已等待的轮数
    g.inited = False            # 当日是否已完成状态恢复

    # 注册 5 分钟定时轮询。run_interval 只在交易时段触发。
    # [核对] 个别版本的函数签名为 run_interval(context, func, seconds)
    run_interval(context, poll_once, seconds=POLL_INTERVAL)

    log("策略初始化完成, 标的=%s, 每 %d 秒轮询一次。" % (g.security, POLL_INTERVAL))


def before_trading_start(context, data):
    """每日盘前: 恢复状态 + 校验底仓。"""
    recover_state()
    g.wait_rounds = 0
    g.inited = True

    held = get_enable_amount(g.security)
    log("盘前检查: %s 可用持仓 = %s 股" % (g.security, held))
    if held < VOLUME:
        log("警告: 可用底仓不足 %d 股, 卖单可能无法成交, 请先补足底仓!" % VOLUME)


def handle_data(context, data):
    """框架强制要求存在的 bar 回调。主逻辑走 run_interval, 这里留空。"""
    pass


# ---------------- 主轮询逻辑 ----------------
def poll_once(context):
    """每 5 分钟执行一次, 等价于原 QMT 版本 while 循环里的一次轮询。"""
    # 启动当下若还没恢复过状态(例如盘中启动), 先补一次恢复
    if not g.inited:
        recover_state()
        g.inited = True

    if not in_trading_time():
        log("非交易时段, 仅观察, 不发起挂单/撤单。")
        return

    buy_done = is_filled(g.buy_order_id)
    sell_done = is_filled(g.sell_order_id)
    log("轮询: 买单成交=%s 卖单成交=%s (已等待 %d 轮)"
        % (buy_done, sell_done, g.wait_rounds))

    # 两腿都无在场单(全新启动 / 上一轮刚了结): 开新一轮
    if g.buy_order_id is None and g.sell_order_id is None:
        log("当前无在场单, 开启新一轮。")
        g.wait_rounds = 0
        price = get_latest_price()
        place_pair(price)
        return

    # 两腿都已全部成交: 开启下一轮
    if buy_done and sell_done:
        log("买卖均已成交, 准备开启下一轮。")
        g.buy_order_id = None
        g.sell_order_id = None
        g.wait_rounds = 0
        price = get_latest_price()
        place_pair(price)
        return

    # 只成交了一半(或都没成交)
    g.wait_rounds += 1
    if g.wait_rounds >= MAX_WAIT_ROUNDS:
        log("连续 %d 轮仍未全部成交, 撤销未成交单并按新价补挂。" % MAX_WAIT_ROUNDS)
        new_price = get_latest_price()

        # 撤掉未成交的那一腿, 并按新价补挂同方向的单; 已成交腿置空
        # 注意: PTrade 撤单为异步, 补挂与撤单在同一轮发出,
        #       极端情况下可能短暂出现同方向两笔委托, 风控敏感可改为下一轮再补挂。
        if not buy_done:
            cancel(g.buy_order_id)
            g.buy_order_id = place_buy(new_price)
        else:
            g.buy_order_id = None

        if not sell_done:
            cancel(g.sell_order_id)
            g.sell_order_id = place_sell(new_price)
        else:
            g.sell_order_id = None

        g.wait_rounds = 0


# ---------------- 行情 ----------------
def get_latest_price():
    """取最新价。优先用快照 last_px, 兜底用最近一根分钟 K 收盘价。"""
    try:
        snap = get_snapshot(g.security)
        # get_snapshot 返回 {security: {field: value}}
        fields = snap.get(g.security, {}) if isinstance(snap, dict) else {}
        # [核对] 最新价字段名: 常见为 'last_px', 也有 'lastPrice'
        price = fields.get("last_px") or fields.get("lastPrice")
        if price and float(price) > 0:
            return round(float(price), 3)
    except Exception as e:
        log("get_snapshot 取价失败, 转用历史K线兜底: %s" % e)

    # 兜底: 最近一根 1 分钟 K 的收盘价
    df = get_history(1, "1m", "close", g.security)
    price = float(df["close"].iloc[-1])
    return round(price, 3)


# ---------------- 下单 / 撤单 ----------------
def place_buy(base_price):
    buy_price = round(base_price - PRICE_OFFSET, 3)
    # [核对] PTrade 限价买: order(security, amount, limit_price=价格), amount 为正
    oid = order(g.security, VOLUME, limit_price=buy_price)
    if not oid:
        log("买单提交失败! 返回=%s" % oid)
        return None
    log("已挂买单: order_id=%s 价格=%s 数量=%s" % (oid, buy_price, VOLUME))
    return oid


def place_sell(base_price):
    sell_price = round(base_price + PRICE_OFFSET, 3)
    # [核对] PTrade 限价卖: 卖出 amount 为负
    oid = order(g.security, -VOLUME, limit_price=sell_price)
    if not oid:
        log("卖单提交失败! 返回=%s" % oid)
        return None
    log("已挂卖单: order_id=%s 价格=%s 数量=%s" % (oid, sell_price, VOLUME))
    return oid


def place_pair(base_price):
    """按 base_price 同时挂一对买卖单。"""
    log("===== 新一轮配对下单, 基准价=%s =====" % base_price)
    g.buy_order_id = place_buy(base_price)
    g.sell_order_id = place_sell(base_price)


def cancel(order_id):
    if order_id is None:
        return
    # [核对] cancel_order 入参: 多数版本接受 order_id 字符串, 个别接受 order 对象
    ret = cancel_order(order_id)
    log("撤单 order_id=%s 返回=%s" % (order_id, ret))


# ---------------- 成交查询 ----------------
def is_filled(order_id):
    """判断某 order_id 是否已【全部成交】。
    - None(该方向无在场单) 视为已了结 -> True
    - 已全部成交 -> True
    - 未成交 / 部分成交 / 已撤 / 废单 -> False (上层据此处理)
    """
    if order_id is None:
        return True
    od = query_order(order_id)
    if od is None:
        # 查不到委托, 保守视为已了结, 避免卡死
        return True
    ordered = abs(_attr(od, ["amount", "order_amount"], 0))
    filled = abs(_attr(od, ["filled", "filled_amount", "business_amount"], 0))
    if ordered > 0 and filled >= ordered:
        return True
    return False


def query_order(order_id):
    """按 order_id 查询单个委托对象, 查不到返回 None。"""
    if order_id is None:
        return None
    # 优先用当日全部委托列表兜底(兼容各版本返回结构)
    try:
        orders = get_orders()
    except Exception:
        orders = None

    if isinstance(orders, dict):
        if order_id in orders:
            return orders[order_id]
        for od in orders.values():
            if str(_attr(od, ["order_id", "entrust_no"], "")) == str(order_id):
                return od
    elif isinstance(orders, (list, tuple)):
        for od in orders:
            if str(_attr(od, ["order_id", "entrust_no"], "")) == str(order_id):
                return od
    return None


# ---------------- 状态恢复 ----------------
def recover_state():
    """从账户恢复本标的仍未了结的买/卖委托, 按方向认领。

    通过 get_open_orders() 拿到所有未完成委托, 过滤出本标的,
    按委托数量正负(或买卖方向)分别认领到买腿/卖腿。
    """
    g.buy_order_id = None
    g.sell_order_id = None

    try:
        open_orders = get_open_orders()
    except Exception as e:
        log("get_open_orders 调用失败, 按全新启动处理: %s" % e)
        return False

    if isinstance(open_orders, dict):
        items = list(open_orders.values())
    elif isinstance(open_orders, (list, tuple)):
        items = list(open_orders)
    else:
        items = []

    recovered = False
    for od in items:
        sym = _attr(od, ["symbol", "security", "stock_code"], "")
        if sym != g.security:
            continue
        oid = _attr(od, ["order_id", "entrust_no"], None)
        amt = _attr(od, ["amount", "order_amount"], 0)
        # 方向判断: 优先用数量正负, 不行再看 is_buy 字段
        is_buy = amt > 0
        if _attr(od, ["is_buy"], None) is not None:
            is_buy = bool(_attr(od, ["is_buy"], True))

        if is_buy and g.buy_order_id is None:
            g.buy_order_id = oid
            recovered = True
            log("恢复在场买单: order_id=%s" % oid)
        elif (not is_buy) and g.sell_order_id is None:
            g.sell_order_id = oid
            recovered = True
            log("恢复在场卖单: order_id=%s" % oid)

    if recovered:
        log("状态恢复完成: 买单=%s 卖单=%s" % (g.buy_order_id, g.sell_order_id))
    else:
        log("未发现本标的在场挂单, 将作为全新启动。")
    return recovered


# ---------------- 工具函数 ----------------
def get_enable_amount(security):
    """查询某标的可用(可卖)持仓数量。"""
    try:
        pos = get_position(security)
        if pos is None:
            return 0
        return int(_attr(pos, ["enable_amount", "can_use_volume", "closeable_amount"], 0))
    except Exception as e:
        log("查询持仓失败: %s" % e)
        return 0


def in_trading_time(now=None):
    """判断当前是否在 A 股连续竞价时段 (09:30-11:30, 13:00-15:00)。
    注意: 仅排除周末, 未排除法定节假日; 托管环境可接入交易日历进一步过滤。
    """
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:
        return False
    t = now.time()
    morning = datetime.time(9, 30) <= t <= datetime.time(11, 30)
    afternoon = datetime.time(13, 0) <= t <= datetime.time(15, 0)
    return morning or afternoon


def _attr(obj, names, default=None):
    """从对象上依次尝试多个属性名(兼容不同 PTrade 版本的字段命名)。
    支持对象属性和 dict 两种形态。
    """
    for name in names:
        if isinstance(obj, dict):
            if name in obj and obj[name] is not None:
                return obj[name]
        else:
            if hasattr(obj, name):
                val = getattr(obj, name)
                if val is not None:
                    return val
    return default
