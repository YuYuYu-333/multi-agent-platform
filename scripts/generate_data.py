"""
统一演示数据生成脚本（青禾便利）

生成全部业务数据与平台演示数据到 SQLite：python scripts/generate_data.py --rebuild
不依赖网络；固定 SEED=42，除密码哈希的随机盐外结果完全确定
"""

from __future__ import annotations

import argparse
import calendar
import random
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import bcrypt

# 路径从本文件位置推导，不依赖当前工作目录
ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "app.db"
SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

SEED = 42
AS_OF = date(2026, 11, 30)
AS_OF_END = datetime(2026, 11, 30, 23, 59, 59)
DEMO_PASSWORD = "Demo@123456"

# 五个大区，每个大区 6 家门店 = 30 家（城市名直接当门店名，保证唯一）
REGION_CITIES = {
    "华东": ["上海", "南京", "杭州", "苏州", "宁波", "合肥"],
    "华北": ["北京", "天津", "济南", "青岛", "石家庄", "太原"],
    "华南": ["广州", "深圳", "佛山", "东莞", "厦门", "南宁"],
    "西南": ["成都", "重庆", "昆明", "贵阳", "绵阳", "乐山"],
    "华中": ["武汉", "长沙", "郑州", "南昌", "洛阳", "宜昌"],
}

# 12 个品类，数量加起来正好 200 个商品 (品类, 数量, 最低价分, 最高价分, 商品名词)
CATEGORY_SPECS = [
    ("饮料", 30, 300, 900, ["乌龙茶", "柠檬气泡水", "蜜桃果汁", "矿泉水", "拿铁咖啡",
                            "茉莉花茶", "电解质水", "青提气泡水", "椰子水", "冷萃咖啡"]),
    ("零食", 25, 500, 1500, ["原味薯片", "海盐苏打饼干", "每日坚果", "芒果干",
                             "巧克力威化", "香辣锅巴", "肉脯", "爆米花"]),
    ("乳品", 15, 400, 1200, ["纯牛奶", "风味酸奶",
                             "燕麦奶", "奶酪棒", "益生菌饮品"]),
    ("鲜食", 20, 600, 2000, ["三角饭团", "金枪鱼三明治", "关东煮",
                             "茶叶蛋", "鲜肉包", "手卷寿司"]),
    ("日用", 20, 500, 3000, ["抽纸", "湿巾", "垃圾袋",
                             "洗手液", "洗洁精", "牙膏"]),
    ("粮油调味", 15, 800, 4000, ["花生油", "大米",
                                 "酱油", "蚝油", "挂面"]),
    ("冷冻食品", 15, 1000, 3500, ["速冻水饺", "煎饺", "冰淇淋",
                                  "冷冻虾仁", "鸡胸肉"]),
    ("烘焙", 15, 500, 1800, ["吐司面包", "牛角包",
                             "蛋挞", "肉松小贝", "欧包"]),
    ("酒类", 10, 1500, 15000, ["精酿啤酒", "干红葡萄酒",
                               "清酒", "威士忌", "起泡酒"]),
    ("个护美妆", 15, 800, 5000, ["洗面奶", "护手霜", "洗发水",
                                 "面膜", "润唇膏"]),
    ("文具百货", 10, 300, 2000, ["中性笔", "笔记本",
                                 "便利贴", "充电线", "雨伞"]),
    ("母婴", 10, 1000, 8000, ["纸尿裤", "婴儿湿巾", "奶瓶",
                              "辅食米粉", "润肤露"]),
]

# 商品名 = 品牌前缀 + 品类名词，组合出来保证 200 个不重名
BRAND_PREFIXES = ["青禾", "清泉", "山野", "拾光", "元气", "轻语", "禾田", "朝露", "北纬", "极简", "小满", "春风"]
PRODUCT_SPECS = ["标准装", "小包装", "家庭装", "组合装"]

# 虚构姓名素材：单姓 + 1~2 个字的名
SURNAMES = list("王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林罗郑梁谢宋唐许韩冯邓曹彭曾")
GIVEN_CHARS = list("伟芳娜敏静丽强磊军洋勇艳杰涛明超霞平刚桂英华玉兰宇泽欣怡子涵浩然思远嘉文晓东雅婷晨曦梓轩一诺佳琪")


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _iso(dt: datetime) -> str:
    """统一时间格式: YYYY-MM-DDTHHH:MM:SS"""
    return dt.isoformat(timespec="seconds")


def _clamp(dt: datetime) -> datetime:
    """所有时间不得越过基准日 2026-11-30 23:59:59"""
    return min(dt, AS_OF_END)


def _random_customer_name(rng: random.Random) -> str:
    """随机虚构姓名: 单姓 + 1~2 个字的名"""
    surname = rng.choice(SURNAMES)
    if rng.random() < 0.55:
        return surname + rng.choice(GIVEN_CHARS)
    return surname + rng.choice(GIVEN_CHARS) + rng.choice(GIVEN_CHARS)


# ---------------------------------------------------------------------------
# 门店 / 商品 / 客户
# ---------------------------------------------------------------------------

def gen_stores(rng: random.Random) -> list[tuple]:
    """30家门店: 5大区 × 6城市, 城市名即门店名"""
    rows = []
    idx = 1
    for region, cities in REGION_CITIES.items():
        for city in cities:
            opened = date(2021, 1, 1) + timedelta(days=rng.randint(0, 1700))
            rows.append((f"S{idx:02d}", f"青禾便利·{city}店", region, city, opened.isoformat()))
            idx += 1
    return rows


def gen_products(rng: random.Random) -> list[tuple]:
    """200 个商品: 按品类规格生成, 价格按 50 分取整"""
    rows = []
    idx = 1
    for category, count, lo, hi, nouns in CATEGORY_SPECS:
        # 品牌前缀 × 商品名词组合出候选名，打乱后取前 count 个（保证不重名）
        combos = [f"{brand}{noun}" for noun in nouns for brand in BRAND_PREFIXES]
        rng.shuffle(combos)
        for name in combos[:count]:
            price = lo + rng.randrange(0, (hi - lo) // 50 + 1) * 50
            status = "on_sale" if rng.random() < 0.92 else "off_sale"
            spec = rng.choice(PRODUCT_SPECS)
            rows.append((f"P{idx:03d}", name, category, price, spec, status))
            idx += 1
    return rows


def gen_customers(rng: random.Random) -> list[tuple]:
    """5000 个客户: 合成手机号唯一, 会员等级按权重分布"""
    rows = []
    phones: set[str] = set()
    levels = ["普通", "银卡", "金卡", "黑金"]
    level_weights = [60, 25, 12, 3]
    start = date(2024, 1, 1)
    end = date(2026, 10, 31)
    span = (end - start).days
    for i in range(1, 5001):
        # 合成手机号, 保证唯一
        while True:
            phone = f"138{rng.randrange(10000000, 100000000):08d}"
            if phone not in phones:
                phones.add(phone)
                break
        reg_date = start + timedelta(days=rng.randint(0, span))
        reg_dt = datetime(reg_date.year, reg_date.month, reg_date.day,
                          rng.randint(8, 22), rng.randint(0, 59), rng.randint(0, 59))
        rows.append((
            f"C{i:05d}",
            _random_customer_name(rng),
            phone,
            _iso(reg_dt),
            rng.choices(levels, weights=level_weights)[0],
        ))
    return rows


# ---------------------------------------------------------------------------
# 订单相关常量
# ---------------------------------------------------------------------------

# 时间范围：2025-12 ~ 2026-11 共 12 个月，权重模拟促销月（6 月、10 月、11 月偏高）
MONTHS = [(2025, 12)] + [(2026, m) for m in range(1, 12)]
MONTH_WEIGHTS = [8, 10, 9, 7, 7, 8, 10, 7, 7, 9, 11, 7]
# 下单小时权重：白天高、凌晨低
HOUR_WEIGHTS = [1, 1, 1, 1, 1, 2, 3, 5, 7, 9, 10, 10, 11, 10, 9, 8, 8, 9, 11, 12, 10, 8, 5, 2]
STATUSES = ["completed", "delivered", "shipped", "paid", "cancelled", "refunded", "refund_pending", "pending_payment"]
STATUS_WEIGHTS = [58, 8, 5, 4, 9, 8, 2, 6]
# 已付款状态（算退款率分母用，和 docs/口径.md 一致）
PAID_STATUSES = {"paid", "shipped", "delivered", "completed", "refunded", "refund_pending"}
# 有物流单的状态
SHIPPED_STATUSES = {"shipped", "delivered", "completed"}

CHANNELS = ["mini_program", "app", "store", "meituan", "jd"]
CHANNEL_WEIGHTS = [40, 25, 20, 10, 5]

# 快递公司 (名称, 运单号前缀)
CARRIERS = [("顺丰速运", "SF"), ("圆通速递", "YT"), ("中通快递", "ZT"), ("京东物流", "JD"), ("韵达快递", "YD")]


# ---------------------------------------------------------------------------
# 日期随机 / 订单数量分配 / 物流单生成
# ---------------------------------------------------------------------------

def _random_day(rng: random.Random) -> date:
    """按月份权重 + 月内随机日, 取一个下单日期"""
    year, month = rng.choices(MONTHS, weights=MONTH_WEIGHTS)[0]
    day = rng.randint(1, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _random_dt(rng: random.Random) -> datetime:
    """随机下单时间: 日期 + 小时权重 + 分秒随机"""
    d = _random_day(rng)
    hour = rng.choices(range(24), weights=HOUR_WEIGHTS)[0]
    return datetime(d.year, d.month, d.day, hour, rng.randint(0, 59), rng.randint(0, 59))


def allocate_order_counts(rng: random.Random, n_customers: int, total_orders: int) -> list[int]:
    """
    给每位客户分配订单数，总和精确等于 total_orders.
    C00001 固定 30 单（user001 演示主账号）；其余约 55% 是复购客户（2~18 单），最后用随机增减把差额补齐到正好 total_orders
    """
    counts = [30]  # C00001 = user001，演示主账号
    rest_n = n_customers - 1
    counts += [1] * rest_n

    # 随机挑 55% 的客户变成复购客户
    repeat_count = int(rest_n * 0.55)
    repeat_indices = rng.sample(range(1, n_customers), k=repeat_count)
    for i in repeat_indices:
        counts[i] = rng.randint(2, 18)

    # 差额补齐：多退少补，但不动 C00001
    diff = total_orders - sum(counts)
    if diff > 0:
        pool = [i for i in range(1, n_customers) if counts[i] < 25]
        for _ in range(diff):
            i = rng.choice(pool)
            counts[i] += 1
            if counts[i] >= 25:
                pool.remove(i)
    elif diff < 0:
        pool = [i for i in range(1, n_customers) if counts[i] > 2]
        for _ in range(-diff):
            i = rng.choice(pool)
            counts[i] -= 1
            if counts[i] <= 2:
                pool.remove(i)
    return counts


def _build_shipment(rng: random.Random, order_id: str, status: str, created: datetime, city: str, ship_seq: int):
    """
    为一笔已发货订单生成 1 条物流单 + 2~4 条轨迹点.
    返回 (shipment_row, event_points)，event_points 是 [(时间, 地点, 描述), ...]
    """
    carrier, prefix = rng.choice(CARRIERS)
    tracking_no = f"{prefix}{ship_seq:08d}{rng.randint(10, 99)}"
    # 下单后 1 天左右发货,时间不得越过基准日
    shipped_dt = _clamp(created + timedelta(days=1, hours=rng.randint(0, 6)))

    if status == "shipped":
        # 还在路上：随机 in_transit / out_for_delivery / exception
        ship_status = rng.choices(["in_transit", "out_for_delivery", "exception"], weights=[80, 15, 5], )[0]
        delivered_at = None
        event_points = [
            (shipped_dt, f"{city}分拨中心", "快件已揽收"),
            (_clamp(shipped_dt + timedelta(hours=rng.randint(4, 12))),
             f"{city}转运中心", "快件运输中"),
        ]
    else:
        # delivered / completed：已签收，4 条轨迹
        ship_status = "delivered"
        delivered_dt = _clamp(shipped_dt + timedelta(days=rng.randint(1, 3), hours=rng.randint(0, 8)))
        delivered_at = _iso(delivered_dt)
        event_points = [
            (shipped_dt, f"{city}分拨中心", "快件已揽收"),
            (_clamp(shipped_dt + timedelta(hours=rng.randint(4, 12))),
             f"{city}转运中心", "快件运输中"),
            (_clamp(delivered_dt - timedelta(hours=3)),
             f"{city}派送点", "快件派送中"),
            (delivered_dt, f"{city}派送点", "快件已签收"),
        ]

    shipment_row = (f"SH{ship_seq:06d}", order_id, carrier, tracking_no, ship_status, _iso(shipped_dt), delivered_at,)
    return shipment_row, event_points


def gen_orders(rng: random.Random, customers: list[tuple], products: list[tuple], stores: list[tuple]):
    """生成 30000 订单、明细、物流单、轨迹，返回 4 个列表"""
    # 1) 先按分配结果把"客户"平铺成订单归属列表，再整体打乱
    # 这样同一客户的订单分散在时间线各处，而不是挤在一起
    counts = allocate_order_counts(rng, len(customers), 30000)
    customer_phones = {row[0]: row[2] for row in customers}

    order_customers: list[str] = []
    for idx, cnt in enumerate(counts, start=1):
        order_customers.extend([f"C{idx:05d}"] * cnt)
    rng.shuffle(order_customers)

    product_pool = [(row[0], row[3]) for row in products]  # (商品ID, 标价分)
    store_cities = {row[0]: row[3] for row in stores}

    orders: list[tuple] = []
    items: list[tuple] = []
    shipments: list[tuple] = []
    events: list[tuple] = []

    item_seq = 0
    ship_seq = 0
    event_seq = 0

    for idx, customer_id in enumerate(order_customers, start=1):
        order_id = f"O{idx:06d}"
        status = rng.choices(STATUSES, weights=STATUS_WEIGHTS)[0]
        created = _random_dt(rng)
        store_id = rng.choice(stores)[0]
        channel = rng.choices(CHANNELS, weights=CHANNEL_WEIGHTS)[0]
        # 订单号 = QH + 下单日期 + 序号，保证唯一
        order_no = f"QH{created:%Y%m%d}{idx:05d}"

        # 已付款状态补支付时间；completed 再补完成时间；都 clamp 到基准日
        paid_at = None
        if status in PAID_STATUSES:
            paid_at = _iso(_clamp(created + timedelta(minutes=rng.randint(1, 30))))
        completed_at = None
        if status == "completed":
            completed_at = _iso(_clamp(created + timedelta(days=rng.randint(1, 5), hours=rng.randint(0, 8))))

        # 2) 商品明细：1~5 种商品，订单级统一折扣
        kinds = rng.choices([1, 2, 3, 4, 5], weights=[15, 30, 28, 17, 10])[0]
        chosen = rng.sample(product_pool, kinds)
        promo = rng.choices([0, 0.05, 0.08, 0.10, 0.15], weights=[55, 15, 12, 10, 8])[0]

        order_item_rows = []
        gross = 0  # 原价合计，用来算优惠金额 discount_cents
        for product_id, list_price in chosen:
            qty = rng.choices([1, 2, 3], weights=[78, 19, 3])[0]
            # 折扣后单价按 10 分（0.1 元）取整，避免出现奇怪的小数
            if promo:
                unit_price = max(1, int(round(list_price * (1 - promo) / 10)) * 10)
            else:
                unit_price = list_price
            amount = unit_price * qty
            gross += list_price * qty
            order_item_rows.append([product_id, qty, unit_price, amount, 0, 0])

        total_amount = sum(r[3] for r in order_item_rows)
        discount_cents = max(0, gross - total_amount)

        # 3) 退款标记：整单 refunded 全退；completed 里 3 % 订单有部分或全额退款
        if status == "refunded":
            for r in order_item_rows:
                r[4] = 1
                r[5] = r[3]
        elif status == "completed" and rng.random() < 0.03:
            pos = rng.randrange(len(order_item_rows))
            r = order_item_rows[pos]
            r[4] = 1
            r[5] = r[3] if rng.random() < 0.5 else max(1, r[3] // 2)

        for product_id, qty, unit_price, amount, refunded, refund_amount in order_item_rows:
            item_seq += 1
            items.append((f"OI{item_seq:07d}",
                          order_id, product_id, qty,
                          unit_price, amount,
                          refunded, refund_amount))

        orders.append((
            order_id, order_no, customer_id, store_id, channel, status, _iso(created), paid_at, completed_at,
            total_amount, discount_cents, customer_phones[customer_id],
        ))

        # 4) 物流单与轨迹：只有 shipped / delivered / completed 三种状态才生成
        if status in SHIPPED_STATUSES:
            ship_seq += 1
            shipment_row, event_points = _build_shipment(rng, order_id, status, created, store_cities[store_id],
                                                         ship_seq)
            shipments.append(shipment_row)

            # 轨迹时间必须单调不减：先 clamp 到基准日，再取 max 保证顺序
            last_time = event_points[0][0]
            for event_time, location, desc in event_points:
                event_time = max(event_time, last_time)
                last_time = event_time
                event_seq += 1
                events.append((f"SE{event_seq:08d}", shipment_row[0], _iso(event_time), location, desc))

    return orders, items, shipments, events


# ---------------------------------------------------------------------------
# 后勤：物料模板 / 员工 / 排班 / 库存 / 物料
# ---------------------------------------------------------------------------

# 每家门店固定盘点这 12 种物料 (名称, 分类, 单位)
MATERIAL_TEMPLATES = [
    ("背心购物袋", "包装", "个"), ("大号购物袋", "包装", "个"),
    ("食品包装盒", "包装", "个"), ("保鲜膜", "包装", "卷"),
    ("消毒液", "清洁", "瓶"), ("玻璃清洁剂", "清洁", "瓶"),
    ("拖把替换头", "清洁", "个"), ("抹布", "清洁", "包"),
    ("小票纸卷", "耗材", "卷"), ("价签纸", "耗材", "卷"),
    ("一次性手套", "耗材", "盒"), ("电池", "耗材", "节"),
]


def gen_employees(rng: random.Random, stores: list[tuple]) -> list[tuple]:
    """120 名员工：每家门店 4 人（店长 / 店员 / 理货 / 兼职各 1 名）"""
    rows = []
    idx = 1
    positions = ["店长", "店员", "理货", "兼职"]
    start = date(2021, 6, 1)
    end = date(2026, 6, 30)
    span = (end - start).days
    for store in stores:
        for position in positions:
            hired = start + timedelta(days=rng.randint(0, span))
            status = "active" if rng.random() < 0.95 else "resigned"
            rows.append((
                f"E{idx:03d}",
                _random_customer_name(rng),
                store[0],
                position,
                f"139{rng.randrange(10000000, 100000000):08d}",
                hired.isoformat(),
                status,
            ))
            idx += 1
    return rows


def gen_shifts(rng: random.Random, stores: list[tuple], employees: list[tuple]):
    """2700 条排班：30 家门店 × 30 天（2026-11-01 ~ 11-30）× 每天 3 个班次.
    每天从本店 4 名员工里抽 3 人，分别上早 / 中 / 晚班，同日不重复。
    """
    shift_times = {
        "早班": ("08:00", "16:00"),
        "中班": ("12:00", "20:00"),
        "晚班": ("16:00", "23:00"),
    }
    # 按门店把员工分组，方便抽取
    by_store: dict[str, list[str]] = {}
    for emp in employees:
        by_store.setdefault(emp[2], []).append(emp[0])

    rows = []
    idx = 0
    start = date(2026, 11, 1)
    for day_offset in range(30):
        work_date = (start + timedelta(days=day_offset)).isoformat()
        for store in stores:
            store_id = store[0]
            # 每天 3 个班次由 4 名员工中的 3 人承担，同日不重复
            picked = rng.sample(by_store[store_id], 3)
            for shift_type, emp_id in zip(["早班", "中班", "晚班"], picked):
                idx += 1
                start_time, end_time = shift_times[shift_type]
                # 最后一个字段 version 是乐观锁版本号，初始 0
                rows.append((f"SHF{idx:06d}", store_id, emp_id, work_date, shift_type, start_time, end_time, 0))
    return rows


def gen_inventory(rng: random.Random, stores: list[tuple], products: list[tuple]):
    """6000 条门店库存：30 门店 × 200 商品.
    库存量按三档分布：低库存 15%、中等 35%、充足 50%，便于演示库存预警.
    """
    rows = []
    idx = 0
    for store in stores:
        for product in products:
            idx += 1
            bucket = rng.choices([0, 1, 2], weights=[15, 35, 50])[0]
            if bucket == 0:
                qty = rng.randint(0, 15)
            elif bucket == 1:
                qty = rng.randint(15, 120)
            else:
                qty = rng.randint(120, 420)
            safety = rng.randint(10, 40)  # 安全库存阈值
            rows.append((f"INV{idx:05d}", store[0], product[0], qty, safety, "2026-11-30T08:00:00"))
    return rows


def gen_materials(rng: random.Random, stores: list[tuple]):
    """360 条门店物料盘点：30 门店 × 12 种物料"""
    rows = []
    idx = 0
    for store in stores:
        for name, category, unit in MATERIAL_TEMPLATES:
            idx += 1
            # 三档库存，方便演示物料盘点预警与审批补货
            qty = rng.choices(
                [rng.randint(0, 5),
                 rng.randint(5, 40),
                 rng.randint(40, 150)],
                weights=[20, 35, 45],
            )[0]
            safety = rng.randint(5, 20)
            rows.append((f"MAT{idx:05d}", store[0], name, category, unit, qty, safety, "2026-11-30T08:00:00"))
    return rows


# ---------------------------------------------------------------------------
# 演示账号 / 售后工单
# ---------------------------------------------------------------------------

def gen_users(rng: random.Random, customers: list[tuple]):
    """32 个账号：admin01 / admin02（管理员）+ user001 ~ user030（C 端，绑定 C00001 ~ C00030）。
    统一使用 bcrypt 哈希，只计算一次后全员复用（演示口令 Demo@123456）。
    """
    pw_hash = bcrypt.hashpw(DEMO_PASSWORD.encode(), bcrypt.gensalt(rounds=10)).decode()
    rows = []
    # 管理员账号：customer_id 为 None
    for i, username in enumerate(["admin01", "admin02"], start=1):
        rows.append((f"U{i:03d}", username, pw_hash, "admin", None, f"管理员{i:02d}", 1, "2026-01-01T09:00:00"))
    # C 端账号：userNNN ↔ C000NN，显示名取客户姓名，注册时间取客户注册时间
    for i in range(1, 31):
        cust = customers[i - 1]
        rows.append((f"U{i + 2:03d}", f"user{i:03d}", pw_hash, "customer", cust[0], cust[1], 1, cust[3]))
    return rows


# 四类售后工单的常见原因
TICKET_REASONS = {
    "refund": ["商品质量问题", "不想要了", "少件漏发", "价格保护"],
    "return": ["收到了但想退货", "规格不合适"],
    "exchange": ["包装破损", "临期商品"],
    "price_diff": ["购买后降价", "活动价未生效"],
}


def gen_after_sales_tickets(rng: random.Random, orders: list[tuple]):
    """1500 条售后工单：从已付款订单里随机抽，状态尽量和订单状态自洽
    （整单 refunded → resolved；refund_pending → open/processing）。
    """
    eligible = [o for o in orders if o[5] in PAID_STATUSES]
    chosen = rng.sample(eligible, 1500)
    rows = []
    for i, order in enumerate(chosen, start=1):
        order_id, customer_id, status_raw, created_str = order[0], order[2], order[5], order[6]
        t_type = rng.choices(["refund", "return", "exchange", "price_diff"], weights=[45, 25, 15, 15])[0]
        # 售后发生在下单后 1~15 天，不能超过基准日
        created = datetime.fromisoformat(created_str) + timedelta(days=rng.randint(1, 15))
        created = _clamp(created)
        # 工单状态与订单状态保持自洽
        if status_raw == "refunded":
            t_status = "resolved"
        elif status_raw == "refund_pending":
            t_status = rng.choices(["open", "processing"], weights=[60, 40])[0]
        else:
            t_status = rng.choices(["resolved", "processing", "open", "rejected"], weights=[60, 15, 15, 10])[0]
        resolved_at = None
        if t_status in ("resolved", "rejected"):
            resolved_at = _iso(_clamp(created + timedelta(days=rng.randint(1, 5))))
        rows.append((
            f"AS{i:04d}", order_id, customer_id, t_type,
            rng.choice(TICKET_REASONS[t_type]), t_status,
            _iso(created), resolved_at,
        ))
    return rows


# ---------------------------------------------------------------------------
# 预置历史会话 / 转人工工单
# ---------------------------------------------------------------------------

# 8 组常见客服话题：(标题, 用户问1, 客服答1, 用户问2, 客服答2)
CHAT_TOPICS = [
    ("查询物流进度", "帮我查一下我的订单到哪了", "您好，已为您查询物流轨迹，包裹当前运输中，预计明日送达。",
     "好的，显示什么时候能签收", "已签收后系统会更新状态，如超时未更新可随时联系我。"),
    ("退换货政策咨询", "买的东西可以七天无理由退吗", "支持七天无理由退货（商品完好、不影响二次销售），我给您说明流程。",
     "那退货运费谁承担", "非质量问题由买家承担，质量问题由店铺承担，可以帮您转人工处理。"),
    ("差价咨询", "我昨天买的牛奶今天降价了能退差价吗", "可以的，7 天内同商品降价可申请差价补偿，我来为您核对订单。",
     "需要自己申请还是系统自动退", "需要核实订单与当前标价，确认后提交差价售后工单。"),
    ("商品咨询", "有没有无糖的气泡水推荐", "有的，青禾青提气泡水等属于无糖系列，我为您推荐几款。",
     "价格大概多少", "价格以商品页实时标价为准，我帮您查询当前售价。"),
    ("会员积分问题", "会员积分怎么获取和使用", "消费可累计积分，积分可在下单时抵扣，具体比例以会员规则为准。",
     "积分会过期吗", "积分有效期内有效，过期前会有提醒，详细规则见会员手册。"),
    ("缺货与补货", "我想买的饭团门店没有货了", "抱歉给您带来不便，我帮您查询附近门店库存或登记补货需求。",
     "别的门店有吗", "已为您查询库存，如附近门店有货可切换门店下单。"),
    ("退款进度", "申请退款三天了还没到账", "已为您查看退款进度，正在处理中，到账时间视支付渠道而定。",
     "太慢了，我要投诉", "理解您的心情，我为您转接人工客服加急处理。"),
    ("营业时间", "你们店几点关门", "青禾便利门店的营业时间以门店公告为准，多数门店营业至 23:00。",
     "周末时间一样吗", "周末多数门店正常营业，个别门店时间可能不同，建议以附近门店为准。"),
]


def gen_chat_seed(rng: random.Random, users: list[tuple]):
    """
    预置 200 条 C 端历史会话（每条 2 问 2 答 = 800 条消息） + 每 5 条会话产生 1 条转人工工单 = 40 条。
    """
    customer_users = [u for u in users if u[3] == "customer"]
    sessions = []
    messages = []
    escalations = []

    msg_seq = 0
    base_start = datetime(2026, 11, 1, 8, 0, 0)
    base_end = datetime(2026, 11, 30, 22, 0, 0)
    span_seconds = int((base_end - base_start).total_seconds())

    for i in range(1, 201):
        user = rng.choice(customer_users)
        user_id, customer_id = user[0], user[4]
        title, q1, a1, q2, a2 = rng.choice(CHAT_TOPICS)
        session_id = f"SES{i:06d}"
        created = base_start + timedelta(seconds=rng.randint(0, span_seconds))
        # 4 条消息的时间依次递增：用户问 → 客服答 → 用户问 → 客服答
        t0 = created
        t1 = t0 + timedelta(seconds=rng.randint(15, 90))
        t2 = t1 + timedelta(seconds=rng.randint(30, 180))
        t3 = t2 + timedelta(seconds=rng.randint(15, 90))

        sessions.append((session_id, user_id, "customer", title, _iso(t0), _iso(t3)))

        for role, content, ts, is_assistant in [
            ("user", q1, t0, False),
            ("assistant", a1, t1, True),
            ("user", q2, t2, False),
            ("assistant", a2, t3, True),
        ]:
            msg_seq += 1
            messages.append((
                f"MSG{msg_seq:08d}", session_id, role, content,
                "customer_service" if is_assistant else None,
                "deepseek-flash" if is_assistant else None,
                None, _iso(ts),
            ))

        # 每 5 条会话产生 1 条转人工工单（200 / 5 = 40）
        if i % 5 == 0:
            e_status = rng.choices(["pending", "processing", "resolved"], weights=[30, 15, 55])[0]
            e_created = t3 + timedelta(minutes=rng.randint(1, 30))
            handled_at = None
            if e_status == "resolved":
                handled_at = _iso(_clamp(e_created + timedelta(hours=rng.randint(1, 24))))
            escalations.append((
                f"ESC{i // 5:04d}", session_id,
                user_id, customer_id,
                title, "用户要求/需要人工处理", e_status,
                _iso(e_created), handled_at,
            ))

    return sessions, messages, escalations


# ---------------------------------------------------------------------------
# 写库与自检
# ---------------------------------------------------------------------------

def _insert_many(conn: sqlite3.Connection, sql: str, rows: list[tuple]) -> None:
    """批量插入；空列表直接跳过"""
    if rows:
        conn.executemany(sql, rows)


def generate(db_path: Path) -> None:
    """建表 → 按依赖顺序生成各表数据 → 写入 → 外键自检 → 打印汇总"""
    rng = random.Random(SEED)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(schema_sql)

        # 按外键依赖顺序生成（被引用的表在前）
        stores = gen_stores(rng)
        products = gen_products(rng)
        customers = gen_customers(rng)
        orders, items, shipments, events = gen_orders(rng, customers, products, stores)
        employees = gen_employees(rng, stores)
        shifts = gen_shifts(rng, stores, employees)
        inventory = gen_inventory(rng, stores, products)
        materials = gen_materials(rng, stores)
        users = gen_users(rng, customers)
        tickets = gen_after_sales_tickets(rng, orders)
        sessions, messages, escalations = gen_chat_seed(rng, users)

        # 整个写入包在一个事务里：中途出错整体回滚，不留半成品库
        with conn:
            _insert_many(conn, "INSERT INTO stores VALUES(?, ?, ?, ?, ?)", stores)
            _insert_many(conn, "INSERT INTO products VALUES(?, ?, ?, ?, ?, ?)", products)
            _insert_many(conn, "INSERT INTO customers VALUES(?, ?, ?, ?, ?)", customers)
            _insert_many(
                conn,
                "INSERT INTO orders (order_id, order_no, customer_id, store_id, channel, status,"
                "created_at, paid_at,completed_at, total_amount_cents, discount_cents,recipient_phone) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                orders,
            )
            _insert_many(conn, "INSERT INTO order_items VALUES(?, ?, ?, ?, ?, ?, ?, ?)", items)
            _insert_many(conn, "INSERT INTO shipments VALUES(?, ?, ?, ?, ?, ?, ?)", shipments)
            _insert_many(conn, "INSERT INTO shipment_events VALUES(?, ?, ?, ?, ?)", events)
            _insert_many(conn, "INSERT INTO after_sales_tickets VALUES(?, ?, ?, ?, ?, ?, ?, ?)", tickets)
            _insert_many(conn, "INSERT INTO employees VALUES(?, ?, ?, ?, ?, ?, ?)", employees)
            _insert_many(conn, "INSERT INTO shifts VALUES(?, ?, ?, ?, ?, ?, ?, ?)", shifts)
            _insert_many(conn, "INSERT INTO inventory VALUES(?, ?, ?, ?, ?, ?)", inventory)
            _insert_many(conn, "INSERT INTO materials VALUES(?, ?, ?, ?, ?, ?, ?, ?)", materials)
            _insert_many(conn, "INSERT INTO users VALUES(?, ?, ?, ?, ?, ?, ?, ?)", users)
            _insert_many(conn, "INSERT INTO chat_sessions VALUES(?, ?, ?, ?, ?, ?)", sessions)
            _insert_many(conn, "INSERT INTO chat_messages VALUES(?, ?, ?, ?, ?, ?, ?, ?)", messages)
            _insert_many(conn, "INSERT INTO escalations VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)", escalations)

        # 外键自检：任何一条对不上就报错，不带病交付数据
        conn.execute("PRAGMA foreign_keys = ON")
        fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            raise RuntimeError(f"外键校验失败:{fk_issues[:5]}")

        # 打印各表行数汇总
        summary = {}
        for table in ["stores", "products", "customers", "orders", "order_items",
                      "shipments", "shipment_events", "after_sales_tickets", "employees",
                      "shifts", "inventory", "materials", "users", "chat_sessions",
                      "chat_messages", "escalations"]:
            summary[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        print("数据生成完成：" + str(db_path))
        for name, count in summary.items():
            print(f"  {name:<20} {count:>7}")
        print(f"  演示口令（仅演示）: {DEMO_PASSWORD}")

    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="生成统一演示数据库")
    parser.add_argument("--rebuild", action="store_true", help="删除已有数据库并重建")
    args = parser.parse_args()

    # 已有库且没加 --rebuild 时拒绝覆盖，避免误删
    if DB_PATH.exists() and not args.rebuild:
        print(f"数据库已存在：{DB_PATH}\n如需重建请加--rebuild", file=sys.stderr)
        return 1

    # 清理旧库及 SQLite 附属文件（-wal / -shm / -journal）
    if DB_PATH.exists():
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = Path(str(DB_PATH) + suffix)
            if p.exists():
                p.unlink()

    generate(DB_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
