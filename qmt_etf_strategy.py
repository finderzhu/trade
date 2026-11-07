# -*- coding: utf-8 -*-
"""
QMT 场内 ETF 配对挂单量化交易程序
================================================

策略说明
--------
标的: 513180.SH (恒生科技ETF, 跨境ETF, 支持 T+0)
前提: 启动前账户已手动持有 >= 20000 股底仓。

循环逻辑:
  1. 取最新价 P, 同时挂一对单:
       买单: 价格 = P - 0.001, 数量 = 20000
       卖单: 价格 = P + 0.001, 数量 = 20000
  2. 每 5 分钟轮询这对单的成交状态。
  3. 两个单都【全部成交】 -> 用最新价开启下一轮。
  4. 连续 4 个 5 分钟(20分钟)后仍只有一个成交:
       撤掉那个未成交单, 按新价补挂缺失方向的单(已成交方不动)。
  5. 任何时刻最多只有一个在场买单 + 一个在场卖单。
  6. 仅在交易时段内挂单/撤单: 09:30-11:30, 13:00-15:00;
     非交易时段轮询时只检查成交, 不发起新单。
  7. 启动时从账户恢复状态: 扫描当日本策略(remark=pair_strategy)
     仍未了结的买/卖委托, 认领回来接着管理, 避免重启后重复下单。

依赖: xtquant (QMT/迅投 miniQMT Python SDK)
运行前请确认 QMT 客户端已启动并登录, 且开通了 Python 交易权限。
"""

import time
import datetime
import random
import sys

from xtquant.xttrader import XtQuantTrader, XtQuantTraderCallback
from xtquant.xttype import StockAccount
from xtquant import xtconstant
from xtquant import xtdata


# ============== 用户配置区 ==============
STOCK_CODE = "513180.SH"        # 标的代码
VOLUME = 20000                   # 每次买/卖固定数量(股)
PRICE_OFFSET = 0.001             # 买价下浮 / 卖价上浮 的偏移量(元)
POLL_INTERVAL = 5 * 60           # 轮询间隔(秒), 5 分钟
MAX_WAIT_ROUNDS = 4              # 只成交一半时, 最多等待的轮数(4 个 5 分钟)

MINI_QMT_PATH = r"D:\\国金QMT交易端\\userdata_mini"   # QMT 客户端的 userdata_mini 路径, 请按实际修改
ACCOUNT_ID = "你的资金账号"       # 券商资金账号, 请按实际修改
ACCOUNT_TYPE = "STOCK"           # 账号类型, 普通股票账户为 STOCK

STRATEGY_REMARK = "pair_strategy"   # 本策略委托备注标记, 用于启动时识别自己的挂单
# =======================================


def log(msg):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now}] {msg}", flush=True)


def in_trading_time(now=None):
    """判断当前是否在 A 股连续竞价交易时段 (09:30-11:30, 13:00-15:00)。"""
    now = now or datetime.datetime.now()
    if now.weekday() >= 5:          # 周六(5)/周日(6) 非交易日
        return False
    t = now.time()
    morning = datetime.time(9, 30) <= t <= datetime.time(11, 30)
    afternoon = datetime.time(13, 0) <= t <= datetime.time(15, 0)
    return morning or afternoon


class MyCallback(XtQuantTraderCallback):
    """交易回调, 仅用于打印异步事件, 主逻辑采用主动轮询。"""

    def on_disconnected(self):
        log("警告: 与交易服务连接断开!")

    def on_order_error(self, order_error):
        log(f"委托失败: order_id={order_error.order_id} "
            f"错误码={order_error.error_id} 错误信息={order_error.error_msg}")

    def on_order_stock_async_response(self, response):
        log(f"异步下单回报: seq={response.seq} order_id={response.order_id}")


class PairTrader:
    def __init__(self, trader, account):
        self.trader = trader
        self.account = account
        # 本轮两个单的 order_id, None 表示该方向当前无在场单
        self.buy_order_id = None
        self.sell_order_id = None

    # ---------- 行情 ----------
    def get_latest_price(self):
        """取最新价。优先用 tick 的 lastPrice。"""
        tick = xtdata.get_full_tick([STOCK_CODE])
        if STOCK_CODE in tick and tick[STOCK_CODE].get("lastPrice"):
            price = tick[STOCK_CODE]["lastPrice"]
            if price and price > 0:
                return round(float(price), 3)
        # 兜底: 用最近一根 1 分钟 K 的收盘价
        df = xtdata.get_market_data_ex(
            ["close"], [STOCK_CODE], period="1m", count=1
        )
        price = float(df[STOCK_CODE]["close"].iloc[-1])
        return round(price, 3)

    # ---------- 下单 ----------
    def place_buy(self, base_price):
        buy_price = round(base_price - PRICE_OFFSET, 3)
        oid = self.trader.order_stock(
            self.account, STOCK_CODE, xtconstant.STOCK_BUY,
            VOLUME, xtconstant.FIX_PRICE, buy_price,
            STRATEGY_REMARK, "buy_leg"
        )
        if oid < 0:
            log(f"买单提交失败! 返回 order_id={oid}")
            return None
        log(f"已挂买单: order_id={oid} 价格={buy_price} 数量={VOLUME}")
        return oid

    def place_sell(self, base_price):
        sell_price = round(base_price + PRICE_OFFSET, 3)
        oid = self.trader.order_stock(
            self.account, STOCK_CODE, xtconstant.STOCK_SELL,
            VOLUME, xtconstant.FIX_PRICE, sell_price,
            STRATEGY_REMARK, "sell_leg"
        )
        if oid < 0:
            log(f"卖单提交失败! 返回 order_id={oid}")
            return None
        log(f"已挂卖单: order_id={oid} 价格={sell_price} 数量={VOLUME}")
        return oid

    def place_pair(self, base_price):
        """按 base_price 同时挂一对买卖单。"""
        log(f"===== 新一轮配对下单, 基准价={base_price} =====")
        self.buy_order_id = self.place_buy(base_price)
        self.sell_order_id = self.place_sell(base_price)

    # ---------- 成交/撤单 ----------
    def is_filled(self, order_id):
        """判断某 order_id 是否已全部成交。"""
        if order_id is None:
            return True  # 该方向无在场单, 视为"已了结"
        order = self.trader.query_stock_order(self.account, order_id)
        if order is None:
            # 查不到, 用委托列表兜底
            orders = self.trader.query_stock_orders(self.account)
            order = next((o for o in orders if o.order_id == order_id), None)
            if order is None:
                return False
        # 全部成交
        if order.order_status == xtconstant.ORDER_SUCCEEDED:
            return True
        # 已撤/废单等终态, 也当作该单不再在场
        if order.order_status in (
            xtconstant.ORDER_CANCELED,
            xtconstant.ORDER_JUNK,
        ):
            return False
        return False

    def cancel(self, order_id):
        if order_id is None:
            return
        ret = self.trader.cancel_order_stock(self.account, order_id)
        log(f"撤单 order_id={order_id} 返回={ret}")

    # ---------- 状态恢复 ----------
    def recover_state(self):
        """启动时从账户恢复本策略仍未了结的买/卖委托。

        扫描当日委托, 认领 remark==STRATEGY_REMARK 且状态为
        "未成交/部分成交/已报" 等在场状态的单, 分别挂到买腿/卖腿。
        返回 True 表示恢复到至少一条在场单(重启续作)。
        """
        active_status = (
            xtconstant.ORDER_UNREPORTED,   # 未报
            xtconstant.ORDER_WAIT_REPORTING,
            xtconstant.ORDER_REPORTED,     # 已报
            xtconstant.ORDER_REPORTED_CANCEL,
            xtconstant.ORDER_PARTSUCC_CANCEL,
            xtconstant.ORDER_PART_SUCC,    # 部分成交
        )
        orders = self.trader.query_stock_orders(self.account)
        recovered = False
        for o in orders:
            if o.stock_code != STOCK_CODE:
                continue
            if o.order_remark != STRATEGY_REMARK:
                continue
            if o.order_status not in active_status:
                continue
            if o.order_type == xtconstant.STOCK_BUY and self.buy_order_id is None:
                self.buy_order_id = o.order_id
                recovered = True
                log(f"恢复在场买单: order_id={o.order_id} 价格={o.price}")
            elif o.order_type == xtconstant.STOCK_SELL and self.sell_order_id is None:
                self.sell_order_id = o.order_id
                recovered = True
                log(f"恢复在场卖单: order_id={o.order_id} 价格={o.price}")
        if recovered:
            log(f"状态恢复完成: 买单={self.buy_order_id} 卖单={self.sell_order_id}")
        else:
            log("未发现本策略的在场挂单, 将作为全新启动。")
        return recovered

    # ---------- 主循环 ----------
    def run(self):
        # 先尝试从账户恢复已有挂单
        recovered = self.recover_state()
        wait_rounds = 0

        if not recovered:
            # 全新启动: 若在交易时段则立即挂一对, 否则等待开盘
            if in_trading_time():
                price = self.get_latest_price()
                self.place_pair(price)
            else:
                log("当前非交易时段, 暂不挂单, 等待开盘。")

        while True:
            time.sleep(POLL_INTERVAL)

            trading = in_trading_time()
            buy_done = self.is_filled(self.buy_order_id)
            sell_done = self.is_filled(self.sell_order_id)
            log(f"轮询: 买单成交={buy_done} 卖单成交={sell_done} "
                f"交易时段={trading} (已等待 {wait_rounds} 轮)")

            # 非交易时段: 只观察, 不发起任何挂单/撤单
            if not trading:
                continue

            # 两腿都无在场单(含全新启动后错过开盘的情况): 开新一轮
            if self.buy_order_id is None and self.sell_order_id is None:
                log("当前无在场单, 开启新一轮。")
                wait_rounds = 0
                price = self.get_latest_price()
                self.place_pair(price)
                continue

            if buy_done and sell_done:
                # 两腿都成交(或都已了结), 开启下一轮
                log("买卖均已成交, 准备开启下一轮。")
                self.buy_order_id = None
                self.sell_order_id = None
                wait_rounds = 0
                price = self.get_latest_price()
                self.place_pair(price)
                continue

            # 只成交了一半(或都没成交)
            wait_rounds += 1
            if wait_rounds >= MAX_WAIT_ROUNDS:
                log(f"连续 {MAX_WAIT_ROUNDS} 轮仍未全部成交, 撤销未成交单并按新价补挂。")
                new_price = self.get_latest_price()

                # 撤掉未成交的那一腿, 并按新价补挂同方向的单; 已成交腿不动
                if not buy_done:
                    self.cancel(self.buy_order_id)
                    time.sleep(1)
                    self.buy_order_id = self.place_buy(new_price)
                else:
                    self.buy_order_id = None  # 买腿已成交, 置空

                if not sell_done:
                    self.cancel(self.sell_order_id)
                    time.sleep(1)
                    self.sell_order_id = self.place_sell(new_price)
                else:
                    self.sell_order_id = None  # 卖腿已成交, 置空

                wait_rounds = 0


def main():
    session_id = int(random.randint(100000, 999999))
    log(f"启动交易, session_id={session_id}")

    trader = XtQuantTrader(MINI_QMT_PATH, session_id)
    callback = MyCallback()
    trader.register_callback(callback)
    trader.start()

    connect_result = trader.connect()
    if connect_result != 0:
        log(f"连接 QMT 交易服务失败, 返回码={connect_result}。请确认 QMT 客户端已启动登录。")
        sys.exit(1)
    log("已连接 QMT 交易服务。")

    account = StockAccount(ACCOUNT_ID, ACCOUNT_TYPE)
    subscribe_result = trader.subscribe(account)
    if subscribe_result != 0:
        log(f"订阅账户失败, 返回码={subscribe_result}。请确认资金账号正确。")
        sys.exit(1)
    log(f"已订阅账户: {ACCOUNT_ID}")

    # 订阅行情
    xtdata.subscribe_quote(STOCK_CODE, period="tick")
    time.sleep(1)

    # 启动前校验底仓
    positions = trader.query_stock_positions(account)
    pos = next((p for p in positions if p.stock_code == STOCK_CODE), None)
    held = pos.can_use_volume if pos else 0
    log(f"当前 {STOCK_CODE} 可用持仓: {held} 股")
    if held < VOLUME:
        log(f"警告: 可用底仓不足 {VOLUME} 股, 卖单可能无法成交。请先补足底仓!")

    strategy = PairTrader(trader, account)
    try:
        strategy.run()
    except KeyboardInterrupt:
        log("手动中断, 退出。")
    finally:
        trader.stop()


if __name__ == "__main__":
    main()
