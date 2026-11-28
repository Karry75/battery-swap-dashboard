# -*- coding: utf-8 -*-
"""数据大屏模块：按城市维度聚合的真实数据接口

数据源全部来自实时主表（t_exchange_order / t_user / t_site / t_exchange /
t_battery / t_device_type），城市归一化规则与 core/overview 保持一致
（_city_core 去掉省市自治区后缀后做包含匹配）。
"""
import logging
import threading
import time

from core import db
from core.cn_labels import (BATTERY_STATUS_CN, UNKNOWN_CN, AUDIT_PROGRESS_CN,
                            SITE_TYPE_CN, cn)
from core.overview import DAY_MS, _now_ms, _today_start_ms, _city_core
from core.filters import (FilterSet, USER_COLUMNS, ORDER_COLUMNS, EXCHANGE_COLUMNS,
                          BATTERY_COLUMNS, AGREEMENT_COLUMNS, parse_ms)

from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger("board.bigscreen")

T = db  # 兼容命名


import re

_PROVINCE_PREFIX = re.compile(
    r"^(北京市|上海市|天津市|重庆市|河北省|山西省|辽宁省|吉林省|黑龙江省|江苏省|浙江省|安徽省|福建省|"
    r"江西省|山东省|河南省|湖北省|湖南省|广东省|海南省|四川省|贵州省|云南省|陕西省|甘肃省|青海省|台湾省|"
    r"内蒙古自治区|广西壮族自治区|西藏自治区|宁夏回族自治区|新疆维吾尔自治区|香港特别行政区|澳门特别行政区)")


def _flt(args, columns):
    """按统一筛选参数构造 FilterSet；空筛选返回 None"""
    if not args:
        return None
    fs = FilterSet(args, columns)
    return fs if fs.has else None


_TIME_KEYS = ("start", "end", "op_start", "op_end", "act_start", "act_end",
              "stop_start", "stop_end")


def _flt_dim(args, columns):
    """只取业务维度筛选（代理商/电池产品/网点/城市等），剥离全部时间范围参数

    存量/快照类指标（留存、总数、设备台数、电池数）本身按「当前状态」统计，
    时间范围只决定统计日（由 _day_bounds 承担）。若把 start/end 一并下推，
    会退化成「只在统计日新建的记录」，导致留存 13006 → 19 这类量级错误，
    且与函数内自带的昨日/本月时间区间冲突（区间相交为空 → 昨日指标恒为 0）。
    """
    if not args:
        return None
    a = {k: v for k, v in args.items() if k not in _TIME_KEYS}
    return _flt(a, columns) if a else None


def _city_like(city):
    """城市名归一化为 LIKE 模式；空/未知返回 None 表示不做城市过滤

    先剥离省份/直辖市前缀（广东省深圳市 -> 深圳市），再按 core/overview
    的 _city_core 规则去省市后缀做包含匹配，兼容两种入库口径。
    """
    if not city:
        return None
    city = _PROVINCE_PREFIX.sub("", str(city)).strip()
    core = _city_core(city)
    if not core or core == "未知":
        return None
    return "%" + core + "%"


def _oem_where(oem_ids, alias):
    if not oem_ids:
        return ""
    return f" AND {alias}.oem_id IN ({','.join(map(str, oem_ids))})"


def _delta(cur, prev):
    """同步环比指数（%）：基数缺失或为 0 时返回 None（前端显示 —）"""
    try:
        cur = float(cur or 0)
        prev = float(prev or 0)
    except (TypeError, ValueError):
        return None
    if prev <= 0:
        return None
    return round((cur - prev) / prev * 100, 1)


# ---------------------------------------------------------------------------
# 统计日基准 & 并发执行 & 轻量缓存
#
# 统计日口径（用户 2026-10 确认）：
#   「今日」    = 时间范围筛选的起始日 00:00 ~ 当前时刻（未选时间范围则取系统今日）
#   「昨日」    = 统计日的前一天 00:00 ~ 24:00 全天（真正相对统计日的昨天）
#   选 10-22 则昨日=10-21 全天；选 10-23 则昨日=10-22 全天。
# ---------------------------------------------------------------------------
def _day_bounds(args):
    """返回 (today_start, today_end, yday_start, yday_end) 毫秒时间戳"""
    today = _today_start_ms()
    _s = parse_ms((args or {}).get("start"), end=False)
    if _s is not None:
        # 把筛选起始时刻对齐到当天 00:00
        lt = time.localtime(_s / 1000.0)
        today = int(time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1)) * 1000)
    yday = today - DAY_MS
    now = _now_ms()
    today_end = min(now, today + DAY_MS) if today + DAY_MS <= now else now
    return today, today_end, yday, today


def _par(*fns):
    """并发执行多个无依赖查询，按传入顺序返回结果；单个失败降级为空 dict"""
    if not fns:
        return []
    if len(fns) == 1:
        try:
            return [fns[0]()]
        except Exception as e:  # noqa: BLE001
            logger.warning("bigscreen 子查询失败: %s", e)
            return [{}]
    with ThreadPoolExecutor(max_workers=min(8, len(fns))) as pool:
        futs = [pool.submit(f) for f in fns]
        out = []
        for f in futs:
            try:
                out.append(f.result())
            except Exception as e:  # noqa: BLE001
                logger.warning("bigscreen 子查询失败: %s", e)
                out.append({})
        return out


_MEM_CACHE = {}
_MEM_TTL = 25.0   # 秒；同一筛选条件下 25s 内复用，避免切页/切城反复打库


def _cache_get(key):
    hit = _MEM_CACHE.get(key)
    if hit and time.time() - hit[0] < _MEM_TTL:
        return hit[1]
    return None


def _cache_put(key, val):
    now = time.time()
    if len(_MEM_CACHE) > 200:      # 简单容量保护
        for k in [k for k, v in _MEM_CACHE.items() if now - v[0] > _MEM_TTL]:
            _MEM_CACHE.pop(k, None)
        if len(_MEM_CACHE) > 400:
            _MEM_CACHE.clear()
    _MEM_CACHE[key] = (now, val)
    return val


def _fkey(name, oem_ids, city, args):
    """缓存键：函数名 + 机构 + 城市 + 全部筛选参数（排序后）"""
    items = tuple(sorted((k, str(v)) for k, v in (args or {}).items())) if args else ()
    return (name, tuple(oem_ids or ()), (city or ""), items)


def cities(oem_ids=None, args=None):

    """城市列表：按订单量排序取 Top 15（订单 t_city_name 为主，补充用户城市）"""
    ow = "o.is_del=0"
    if oem_ids:
        ow += f" AND o.oem_id IN ({','.join(map(str, oem_ids))})"
    of = _flt(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()
    rows = db.query_fast(
        f"SELECT COALESCE(NULLIF(o.t_city_name,''),'') city, COUNT(*) cnt, "
        f"COUNT(DISTINCT o.take_user_id) users "
        f"FROM t_exchange_order o WHERE {ow} GROUP BY city ORDER BY cnt DESC LIMIT 50")
    uw = "u.is_del=0"
    if oem_ids:
        uw += f" AND u.oem_id IN ({','.join(map(str, oem_ids))})"
    uf = _flt(args, USER_COLUMNS)
    if uf:
        uw += uf.and_clause()
    urows = db.query_fast(f"SELECT COALESCE(NULLIF(u.city,''),'') city, COUNT(*) c FROM t_user u WHERE {uw} GROUP BY city")
    umap = {_city_core(r["city"]): int(r["c"]) for r in urows if r["city"]}

    out = []
    seen = set()
    for r in rows:
        city = r["city"] or "未知城市"
        key = _city_core(city)
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({
            "city": city,
            "core": key,
            "orders": int(r["cnt"] or 0),
            "users": int(r["users"] or 0) + umap.get(key, 0),
        })
    # 补充只有用户没有订单的城市
    for city, c in umap.items():
        if city and city not in seen and city != "未知":
            seen.add(city)
            out.append({"city": city, "core": city, "orders": 0, "users": c})
    out.sort(key=lambda x: -x["orders"])
    return out[:15]


def summary(oem_ids=None, city=None, args=None):
    """城市大屏核心指标：用户 / 柜 / 电池 / 今日换电 / 今日收入 / 本月收入与目标完成度

    口径（用户确认）：
      - today_new_users    协议口径：统计日激活且当前 status IN ('working','owe_rent') 去重用户
      - today_register_users 注册口径：t_user.create_time 落在统计日
      - 昨日基数一律取统计日前一天 00:00~24:00 全天
    查询经 _par 并发执行 + 25s 进程内缓存，首屏明显快于原串行 16 次查询。
    """
    ck = _fkey("summary", oem_ids, city, args)
    hit = _cache_get(ck)
    if hit is not None:
        return hit

    ulike = _city_like(city)
    t0, t1, y0, y1 = _day_bounds(args)
    now = _now_ms()

    uw = "u.is_del=0" + _oem_where(oem_ids, "u")
    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    if ulike:
        uw += " AND u.city LIKE %s"
        ow += " AND COALESCE(NULLIF(o.site_city,''),o.t_city_name) LIKE %s"
    uf = _flt_dim(args, USER_COLUMNS)
    if uf:
        uw += uf.and_clause()
    # 注册口径（用户总量 / 今日新增注册）：注册用户本身没有代理商·网点归属，只按城市统计，
    # 不随代理商/电池产品/网点维度收敛（否则注册数会被协议子查询大幅吃掉）
    uw_g = "u.is_del=0" + _oem_where(oem_ids, "u")
    if ulike:
        uw_g += " AND u.city LIKE %s"
    of = _flt_dim(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()

    po = (ulike,) if ulike else ()
    pu = (ulike,) if ulike else ()

    # 月份边界（按统计日所在月）
    lt = time.localtime(t0 / 1000.0)
    m0 = int(time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)) * 1000)
    m1 = int(time.mktime((lt.tm_year + (1 if lt.tm_mon == 12 else 0),
                          1 if lt.tm_mon == 12 else lt.tm_mon + 1,
                          1, 0, 0, 0, 0, 0, -1)) * 1000)
    pm_mon, pm_year = lt.tm_mon - 1, lt.tm_year
    if pm_mon <= 0:
        pm_mon, pm_year = 12, lt.tm_year - 1
    pm_start = int(time.mktime((pm_year, pm_mon, 1, 0, 0, 0, 0, 0, -1)) * 1000)

    # 协议类指标按「用户所在城市」归属（与现网留存口径一致：深圳 = 13021 级别）
    agw = "a.is_del=0" + _oem_where(oem_ids, "a")
    agp = ()
    if ulike:
        agw += " AND u.city LIKE %s"
        agp = (ulike,)
    agf = _flt_dim(args, AGREEMENT_COLUMNS)
    if agf:
        agw += agf.and_clause()

    def q_user():
        return db.query_fast(
            f"SELECT COUNT(*) c, "
            f"SUM(CASE WHEN u.create_time>={t0} AND u.create_time<={t1} THEN 1 ELSE 0 END) today_reg, "
            f"SUM(CASE WHEN u.create_time>={y0} AND u.create_time<{y1} THEN 1 ELSE 0 END) yday_reg "
            f"FROM t_user u WHERE {uw_g}", pu)[0]

    def q_agr():
        return db.query_fast(
            f"SELECT "
            f"COUNT(DISTINCT CASE WHEN a.status IN ('working','owe_rent') THEN a.user_id END) retained, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  AND a.status IN ('working','owe_rent') THEN a.user_id END) new_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  THEN a.user_id END) act_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  AND a.status IN ('working','owe_rent') AND u.create_time>{t0} AND u.create_time<={t1} "
            f"  THEN a.user_id END) reg_act_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>={y0} AND a.activation_time<{y1} "
            f"  AND a.status IN ('working','owe_rent') THEN a.user_id END) new_yday, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>={y0} AND a.activation_time<{y1} "
            f"  THEN a.user_id END) act_yday, "
            f"COUNT(DISTINCT CASE WHEN a.stop_time>{t0} AND a.stop_time<={t1} "
            f"  AND (a.is_replacement IS NULL OR a.is_replacement=0) THEN a.user_id END) uns_today, "
            f"COUNT(DISTINCT CASE WHEN a.stop_time>={y0} AND a.stop_time<{y1} "
            f"  AND (a.is_replacement IS NULL OR a.is_replacement=0) THEN a.user_id END) uns_yday "
            f"FROM t_exchange_agreement a LEFT JOIN t_user u ON u.id=a.user_id "
            f"WHERE {agw}", agp)[0]

    def q_today():
        return db.query_fast(
            f"SELECT COUNT(*) cnt, COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee, "
            f"COUNT(DISTINCT o.take_user_id) users "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{t0} AND o.create_time<={t1}", po)[0]

    def q_yday():
        return db.query_fast(
            f"SELECT COUNT(*) cnt, COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee, "
            f"COUNT(DISTINCT o.take_user_id) users "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>={y0} AND o.create_time<{y1}", po)[0]

    def q_month():
        # 本月收入 + 近12个月月均（不含本月）：一次扫描区间，条件聚合出两段
        hist_start = pm_start - 12 * 30 * DAY_MS
        return db.query_fast(
            f"SELECT "
            f"SUM(CASE WHEN o.create_time>={m0} THEN COALESCE(o.real_pay_price,0)+COALESCE(o.expend_power_fee,0) ELSE 0 END) fee, "
            f"SUM(CASE WHEN o.create_time<{m0} THEN COALESCE(o.real_pay_price,0)+COALESCE(o.expend_power_fee,0) ELSE 0 END) hist "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{hist_start} AND o.create_time<{m1}", po)[0]

    def q_pm():
        pm_end = pm_start + (lt.tm_mday - 1) * DAY_MS + (now - t0)
        return db.query_fast(
            f"SELECT COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{pm_start} AND o.create_time<={pm_end}", po)[0]

    def q_ex():
        exw = "e.is_del=0" + _oem_where(oem_ids, "e")
        exf = _flt_dim(args, EXCHANGE_COLUMNS)
        if exf:
            exw += exf.and_clause()
        exp = ()
        if ulike:
            exw += " AND s.city LIKE %s"
            exp = (ulike,)
        return db.query_fast(
            f"SELECT COUNT(*) total, "
            f"SUM(CASE WHEN e.online_status='online' THEN 1 ELSE 0 END) onn, "
            f"SUM(CASE WHEN e.online_status='offline' THEN 1 ELSE 0 END) offn "
            f"FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 WHERE {exw}", exp)[0]

    def q_bt():
        # 电池表无代理商/网点归属列（b.agency_id 全为 0），强行下推会归零；
        # 电池总数属聚合基数，只跟随城市 + 自身属性（电池产品）收敛
        btw = "b.is_del=0" + _oem_where(oem_ids, "b")
        bargs = {k: v for k, v in (args or {}).items() if k in ("battery_product_id",)}
        btf = _flt(bargs, BATTERY_COLUMNS) if bargs else None
        if btf:
            btw += btf.and_clause()
        btp = ()
        if ulike:
            btw += " AND b.last_location_address LIKE %s"
            btp = (ulike,)
        return db.query_fast(f"SELECT COUNT(*) c FROM t_battery b WHERE {btw}", btp)[0]

    u, act, t, ty, mi, pm, ex, bt = _par(q_user, q_agr, q_today, q_yday, q_month, q_pm, q_ex, q_bt)
    u, act, t, ty, mi, pm, ex, bt = [x or {} for x in (u, act, t, ty, mi, pm, ex, bt)]

    def _i(d, k):
        try:
            return int((d or {}).get(k) or 0)
        except (TypeError, ValueError):
            return 0

    def _f(d, k):
        try:
            return float((d or {}).get(k) or 0)
        except (TypeError, ValueError):
            return 0.0

    month_income = round(_f(mi, "fee"), 2)
    month_target = round(_f(mi, "hist") / 11.0, 2)
    target_rate = round(month_income / month_target * 100, 1) if month_target > 0 else 0
    pm_income = round(_f(pm, "fee"), 2)
    pm_rate = round(pm_income / month_target * 100, 1) if month_target > 0 else 0

    out = {
        "city": city or "全部城市",
        "stat_date": time.strftime("%Y-%m-%d", time.localtime(t0 / 1000.0)),
        "yesterday": time.strftime("%Y-%m-%d", time.localtime(y0 / 1000.0)),
        "total_users": _i(u, "c"),
        "today_new_users": _i(act, "new_today"),
        "today_register_users": _i(u, "today_reg"),
        "today_activate_users": _i(act, "act_today"),
        "today_unsub_users": _i(act, "uns_today"),
        "retained_users": _i(act, "retained"),
        "today_reg_activate_users": _i(act, "reg_act_today"),
        "today_exchange": _i(t, "cnt"),
        "today_fee": round(_f(t, "fee"), 2),
        "today_users": _i(t, "users"),
        "month_income": month_income,
        "month_target": month_target,
        "month_target_rate": target_rate,
        "yesterday_new_users": _i(act, "new_yday"),
        "yesterday_activate_users": _i(act, "act_yday"),
        "yesterday_register_users": _i(u, "yday_reg"),
        "yesterday_unsub_users": _i(act, "uns_yday"),
        "yesterday_exchange": _i(ty, "cnt"),
        "yesterday_fee": round(_f(ty, "fee"), 2),
        "yesterday_users": _i(ty, "users"),
        "prev": {
            "total_users": _i(u, "c") - _i(u, "today_reg"),
            "today_new_users": _i(act, "new_yday"),
            "today_register_users": _i(u, "yday_reg"),
            "today_activate_users": _i(act, "act_yday"),
            "today_unsub_users": _i(act, "uns_yday"),
            "today_users": _i(ty, "users"),
            "today_exchange": _i(ty, "cnt"),
            "today_fee": round(_f(ty, "fee"), 2),
            "month_income": pm_income,
            "month_target_rate": pm_rate,
        },
        "deltas": {
            "total_users": _delta(_i(u, "c"), _i(u, "c") - _i(u, "today_reg")),
            "today_new_users": _delta(_i(act, "new_today"), _i(act, "new_yday")),
            "today_register_users": _delta(_i(u, "today_reg"), _i(u, "yday_reg")),
            "today_activate_users": _delta(_i(act, "act_today"), _i(act, "act_yday")),
            "today_unsub_users": _delta(_i(act, "uns_today"), _i(act, "uns_yday")),
            "today_users": _delta(_i(t, "users"), _i(ty, "users")),
            "today_exchange": _delta(_i(t, "cnt"), _i(ty, "cnt")),
            "today_fee": _delta(_f(t, "fee"), _f(ty, "fee")),
            "month_income": _delta(month_income, pm_income),
            "month_target_rate": _delta(target_rate, pm_rate),
        },
        "exchanges": {
            "total": _i(ex, "total"),
            "online": _i(ex, "onn"),
            "offline": _i(ex, "offn"),
        },
        "battery_total": _i(bt, "c"),
    }
    return _cache_put(ck, out)


def user_overview(oem_ids=None, city=None, args=None):
    """用户总览卡片（大屏）：留存 / 生效中 / 欠租 / 退订 / 换电 / 昨日系列（相对统计日）

    口径（用户确认）：
      - 留存用户  = 协议 status IN ('working','owe_rent') 的 user_id 去重
      - 新增用户  = 今日激活 且 当前 status IN ('working','owe_rent') 的 user_id 去重（协议口径）
      - 今日新增注册 = t_user.create_time 落在统计日的注册数；与「新增用户」一并算转化率
      - 昨日*     = 统计日前一天 00:00~24:00 全天（选 10-22 则昨日=10-21）
    联动：城市 / 代理商 / 电池产品 / 网点 / 时间范围 全部下推 SQL
    """
    key = _fkey("user_overview", oem_ids, city, args)
    hit = _cache_get(key)
    if hit is not None:
        return hit

    ulike = _city_like(city)
    t0, t1, y0, y1 = _day_bounds(args)
    lt = time.localtime(t0 / 1000.0)
    m0 = int(time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1)) * 1000)
    m1 = int(time.mktime((lt.tm_year + (1 if lt.tm_mon == 12 else 0),
                          1 if lt.tm_mon == 12 else lt.tm_mon + 1,
                          1, 0, 0, 0, 0, 0, -1)) * 1000)

    # ---- 用户表
    uw = "u.is_del=0" + _oem_where(oem_ids, "u")
    up = ()
    if ulike:
        uw += " AND u.city LIKE %s"
        up = (ulike,)
    uf = _flt_dim(args, USER_COLUMNS)
    if uf:
        uw += uf.and_clause()
    # 注册口径用户集合：仅城市归属，不随代理商/产品/网点收敛（注册用户无这些归属）
    uw_g = "u.is_del=0" + _oem_where(oem_ids, "u")
    if ulike:
        uw_g += " AND u.city LIKE %s"

    # ---- 协议表
    aw = "a.is_del=0" + _oem_where(oem_ids, "a")
    ap = ()
    if ulike:
        aw += " AND u.city LIKE %s"     # 留存/新增按用户所在城市归属（现网口径）
        ap = (ulike,)
    af = _flt_dim(args, AGREEMENT_COLUMNS)
    if af:
        aw += af.and_clause()

    # ---- 订单表
    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    op = ()
    if ulike:
        ow += " AND COALESCE(NULLIF(o.site_city,''),o.t_city_name) LIKE %s"
        op = (ulike,)
    of = _flt_dim(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()

    # ---- 车辆表（无城市/网点直连列，作为总量类指标不参与城市筛选）
    bw = "b.is_del=0" + _oem_where(oem_ids, "b")

    def q_user():
        return db.query_fast(
            f"SELECT COUNT(*) total, "
            f"SUM(CASE WHEN u.create_time>={t0} AND u.create_time<={t1} THEN 1 ELSE 0 END) today_reg, "
            f"SUM(CASE WHEN u.create_time>={y0} AND u.create_time<{y1} THEN 1 ELSE 0 END) yday_reg "
            f"FROM t_user u WHERE {uw_g}", up)[0]

    def q_agr():
        return db.query_fast(
            f"SELECT "
            f"COUNT(DISTINCT CASE WHEN a.status IN ('working','owe_rent') THEN a.user_id END) retained, "
            f"COUNT(DISTINCT CASE WHEN a.status='working' THEN a.user_id END) working, "
            f"COUNT(DISTINCT CASE WHEN a.status='owe_rent' THEN a.user_id END) owe, "
            f"COUNT(DISTINCT CASE WHEN a.status='unsubscribing' THEN a.user_id END) unsub, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  AND a.status IN ('working','owe_rent') THEN a.user_id END) new_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  THEN a.user_id END) act_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>{t0} AND a.activation_time<={t1} "
            f"  AND a.status IN ('working','owe_rent') AND u.create_time>{t0} AND u.create_time<={t1} "
            f"  THEN a.user_id END) reg_act_today, "
            f"COUNT(DISTINCT CASE WHEN a.activation_time>={y0} AND a.activation_time<{y1} "
            f"  AND a.status IN ('working','owe_rent') THEN a.user_id END) new_yday, "
            f"COUNT(CASE WHEN a.create_time>={y0} AND a.create_time<{y1} AND a.status='working' "
            f"  THEN 1 END) renew_yday "
            f"FROM t_exchange_agreement a LEFT JOIN t_user u ON u.id=a.user_id "
            f"WHERE {aw}", ap)[0]

    def q_ord():
        # 全表总量与区间指标分开：区间查询限定在统计月内，避免对千万级订单表做全表条件扫描
        total = db.query_fast(f"SELECT COUNT(*) c FROM t_exchange_order o WHERE {ow}", op)[0]
        win = db.query_fast(
            f"SELECT "
            f"SUM(CASE WHEN o.create_time>={y0} AND o.create_time<{y1} THEN 1 ELSE 0 END) yday, "
            f"SUM(CASE WHEN o.create_time>={m0} AND o.create_time<{m1} THEN 1 ELSE 0 END) mth, "
            f"SUM(CASE WHEN o.create_time>={y0} AND o.create_time<{y1} THEN COALESCE(o.use_power,0) ELSE 0 END) yday_p, "
            f"SUM(CASE WHEN o.create_time>={m0} AND o.create_time<{m1} THEN COALESCE(o.use_power,0) ELSE 0 END) mth_p, "
            f"SUM(CASE WHEN o.create_time>={y0} AND o.create_time<{y1} "
            f"  THEN COALESCE(o.real_pay_price,0)+COALESCE(o.expend_power_fee,0) ELSE 0 END) yday_fee "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>={m0} AND o.create_time<{m1}", op)[0]
        return {"total": total.get("c", 0), "win": win}

    def q_bike():
        return db.query_fast(
            f"SELECT COUNT(*) all_cnt, "
            f"SUM(CASE WHEN b.exchange_agreement_id>0 AND b.is_binding=1 THEN 1 ELSE 0 END) eff "
            f"FROM t_bike b WHERE {bw}")[0]

    def q_low():
        try:
            return db.query_fast("SELECT COUNT(*) c FROM t_user_etl e WHERE e.is_low_frequency=1")[0]
        except Exception:  # noqa: BLE001
            return {"c": 0}

    r_user, r_agr, r_ord, r_bike, r_low = _par(q_user, q_agr, q_ord, q_bike, q_low)
    r_user = r_user or {}
    r_agr = r_agr or {}
    r_ord = r_ord or {}
    win = (r_ord.get("win") or {})
    r_bike = r_bike or {}
    r_low = r_low or {}

    def _i(d, k):
        try:
            return int((d or {}).get(k) or 0)
        except (TypeError, ValueError):
            return 0

    today_reg = _i(r_user, "today_reg")
    new_users = _i(r_agr, "new_today")
    out = {
        # 车辆（总量类，不随城市筛选）
        "bike_effective": _i(r_bike, "eff"),
        "bike_all": _i(r_bike, "all_cnt"),
        # 协议状态
        "retained_users": _i(r_agr, "retained"),
        "user_working": _i(r_agr, "working"),
        "owe_rent": _i(r_agr, "owe"),
        "unsubscribing": _i(r_agr, "unsub"),
        "low_frequency": _i(r_low, "c"),
        # 新增与转化
        "new_users": new_users,
        "today_activate": _i(r_agr, "act_today"),
        "today_register": today_reg,
        "new_user_converted": _i(r_agr, "reg_act_today"),   # 今日注册且今日激活（真实新客成交）
        "convert_rate": round(_i(r_agr, "reg_act_today") / today_reg * 100, 1) if today_reg > 0 else 0,
        # 昨日（统计日前一天全天）
        "new_yesterday": _i(r_agr, "new_yday"),
        "renew_yesterday": _i(r_agr, "renew_yday"),
        "register_yesterday": _i(r_user, "yday_reg"),
        "exchange_yesterday": _i(win, "yday"),
        "power_yesterday": _i(win, "yday_p"),
        "fee_yesterday": round(float(win.get("yday_fee") or 0), 2),
        # 累计 / 本月
        "exchange_total": _i(r_ord, "total"),
        "exchange_month": _i(win, "mth"),
        "power_month": _i(win, "mth_p"),
        # 统计日说明
        "stat_date": time.strftime("%Y-%m-%d", time.localtime(t0 / 1000.0)),
        "yesterday": time.strftime("%Y-%m-%d", time.localtime(y0 / 1000.0)),
    }
    return _cache_put(key, out)


def reg_top(oem_ids=None, city=None, args=None, days=30):
    """城市级「网点/换电分布 TOP」：只算 换电柜数 + N 天换电量，两条快聚合。

    大屏原来复用 /api/overview/regions（3 条跨城全表分组，实测 8~18s），
    这里是它的轻量替代：口径一致（柜按所属网点城市、订单按 t_city_name），
    但不做用户/电池/里程等无关聚合，实测 ~2.5s。
    """
    ulike = _city_like(city)
    start = _now_ms() - days * DAY_MS
    exf = _flt(args, EXCHANGE_COLUMNS)
    of = _flt(args, ORDER_COLUMNS)

    exw = "e.is_del=0" + _oem_where(oem_ids, "e")
    if exf:
        exw += exf.and_clause()
    exp = ()
    if ulike:
        exw += " AND s.city LIKE %s"
        exp = (ulike,)

    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    if of:
        ow += of.and_clause()
    op = ()
    if ulike:
        ow += " AND o.t_city_name LIKE %s"
        op = (ulike,)

    with ThreadPoolExecutor(max_workers=2) as ex:
        fx = ex.submit(db.query_fast,
                       f"SELECT COALESCE(NULLIF(s.city,''),'未知') city, COUNT(*) c "
                       f"FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
                       f"WHERE {exw} GROUP BY city", exp)
        fo = ex.submit(db.query_fast,
                       f"SELECT COALESCE(NULLIF(o.t_city_name,''),'未知城市') city, COUNT(*) c "
                       f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{start} GROUP BY city", op)
        exrows, orows = fx.result(), fo.result()

    def _key(name):
        """城市归一键：先剥省/直辖市前缀，再按 _city_core 去后缀（深圳 vs 广东省深圳市 归一）"""
        return _city_core(_PROVINCE_PREFIX.sub("", str(name or "")).strip())

    exmap, exlabel = {}, {}
    for r in exrows:
        k = _key(r["city"])
        exmap[k] = exmap.get(k, 0) + int(r["c"] or 0)
        exlabel.setdefault(k, r["city"])

    out, seen = [], set()
    for r in orows:
        k = _key(r["city"])
        seen.add(k)
        out.append({"city": r["city"],
                    "exchange_count": exmap.get(k, 0),
                    "exchange_30d": int(r["c"] or 0)})
    out.sort(key=lambda x: x["exchange_30d"], reverse=True)
    for k, v in exmap.items():
        if k not in seen:
            out.append({"city": exlabel.get(k, k), "exchange_count": v, "exchange_30d": 0})
    return out[:30]


def regions(oem_ids=None, city=None, args=None):

    """区域分布（区级）：用户 / 留存用户 / 网点 / 电池 / 累计换电 / 累计骑行 / 柜 / 今日单量 / 今日收入"""
    ulike = _city_like(city)
    today = _today_start_ms()
    now = _now_ms()

    # --- 用户数
    uw = "u.is_del=0" + _oem_where(oem_ids, "u")
    up = ()
    if ulike:
        uw += " AND u.city LIKE %s"
        up = (ulike,)
    uf = _flt(args, USER_COLUMNS)
    if uf:
        uw += uf.and_clause()
    urows = db.query_fast(
        f"SELECT COALESCE(NULLIF(u.area,''),'未知') area, COUNT(*) c "
        f"FROM t_user u WHERE {uw} AND u.area<>'' GROUP BY area ORDER BY c DESC LIMIT 30", up)
    umap = {r["area"]: int(r["c"] or 0) for r in urows}

    # --- 留存用户数（协议生效中 working + 已欠租 owe_rent）
    rw = "a.is_del=0 AND u.is_del=0" + _oem_where(oem_ids, "a")
    rp = ()
    if ulike:
        rw += " AND u.city LIKE %s"
        rp = (ulike,)
    rrows = db.query_fast(
        f"SELECT COALESCE(NULLIF(u.area,''),'未知') area, COUNT(DISTINCT a.user_id) c "
        f"FROM t_exchange_agreement a JOIN t_user u ON a.user_id=u.id "
        f"WHERE {rw} AND u.area<>'' AND a.status IN ('working','owe_rent') "
        f"GROUP BY area ORDER BY c DESC LIMIT 30", rp)
    rmap = {r["area"]: int(r["c"] or 0) for r in rrows}

    # --- 网点数（已开业网点 audit_progress=have_opened）
    sw = "s.is_del=0 AND s.audit_progress='have_opened'" + _oem_where(oem_ids, "s")
    sp = ()
    if ulike:
        sw += " AND s.city LIKE %s"
        sp = (ulike,)
    srows = db.query_fast(
        f"SELECT COALESCE(NULLIF(s.area,''),'未知') area, COUNT(*) c "
        f"FROM t_site s WHERE {sw} AND s.area<>'' GROUP BY area ORDER BY c DESC LIMIT 30", sp)
    smap = {r["area"]: int(r["c"] or 0) for r in srows}

    # --- 换电柜数（按所属网点区域）
    exw = "e.is_del=0" + _oem_where(oem_ids, "e")
    exp = ()
    if ulike:
        # 只按所属网点的城市过滤：若叠加 e.last_location_address 匹配，
        # 会把网点在杭州/广州、但定位地址文本里含"深圳"的柜机算进来，导致筛选某市时串入他城区域
        exw += " AND s.city LIKE %s"
        exp = (ulike,)
    exf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "e.agency_id",
                      "site_id": "e.site_id", "brand_id": "e.brand_id", "device_sn": "e.device_sn"})
    if exf:
        exw += exf.and_clause()
    exrows = db.query_fast(
        f"SELECT COALESCE(NULLIF(s.area,''),'未知') area, COUNT(*) c "
        f"FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        f"WHERE {exw} AND s.area<>'' GROUP BY area ORDER BY c DESC LIMIT 30", exp)
    exmap = {r["area"]: int(r["c"] or 0) for r in exrows}

    # --- 电池数 = 用户车辆电池(使用中,按车辆网点) + 柜内电池(按柜机网点) + 运营仓库电池(按最后定位地址)
    #     注意：三路查询都必须带城市条件，否则筛选某市时会混入其他城市的区域（跨城串数据）
    btw = "b.is_del=0" + _oem_where(oem_ids, "b")
    btp = ()
    btf = _flt(args, BATTERY_COLUMNS)
    if btf:
        btw += btf.and_clause()
    cabw, cabp = btw, btp
    vehw, vehp = btw, btp
    whw, whp = btw, btp
    if ulike:
        cabw += " AND s.city LIKE %s"
        cabp = btp + (ulike,)
        vehw += " AND s.city LIKE %s"
        vehp = btp + (ulike,)
        # 仓库电池无结构化城市字段：不再用 last_location_address LIKE 过滤，
        # 否则"自深圳仓调拨至东莞"这类地址会把外城电池串入当前城市；
        # 改为全量取回，由下方 _addr_uniq_city / _addr_uniq_area 唯一解析后过滤、归属

    cabrows = db.query_fast(
        f"SELECT COALESCE(NULLIF(s.area,''),'未知') area, COUNT(*) c "
        f"FROM t_battery b JOIN t_exchange e ON e.device_sn=b.last_upload_exchange_sn AND e.is_del=0 "
        f"LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        f"WHERE {cabw} AND b.battery_status<>'using' AND b.battery_status<>'scrap' "
        f"AND b.last_upload_exchange_sn IS NOT NULL AND b.last_upload_exchange_sn<>'' "
        f"GROUP BY area", cabp)
    cabmap = {r["area"]: int(r["c"] or 0) for r in cabrows}
    vehrows = db.query_fast(
        f"SELECT COALESCE(NULLIF(s.area,''),'未知') area, COUNT(*) c "
        f"FROM t_battery b JOIN t_bike k ON k.id=b.bike_id AND k.is_del=0 "
        f"LEFT JOIN t_site s ON s.id=k.site_id AND s.is_del=0 "
        f"WHERE {vehw} AND b.battery_status='using' AND s.area<>'' GROUP BY area", vehp)
    vehmap = {r["area"]: int(r["c"] or 0) for r in vehrows}
    try:
        whrows = db.query_fast(
            f"SELECT COALESCE(NULLIF(b.last_location_address,''),'') addr, COUNT(*) c "
            f"FROM t_battery b WHERE {whw} AND b.battery_status<>'using' AND b.battery_status<>'scrap' "
            f"AND (b.last_upload_exchange_sn IS NULL OR b.last_upload_exchange_sn='') "
            f"GROUP BY addr", whp, cache_tag="bigscreen.regions.battery_wh")
    except Exception as e:  # noqa: BLE001
        logger.warning("regions 仓库电池查询失败: %s", e)
        whrows = []
    target_city = None
    if city:
        _tc = _PROVINCE_PREFIX.sub("", str(city)).strip() or str(city).strip()
        target_city = _city_core(_tc)
    wallets = []
    for r in whrows:
        addr = r["addr"]
        if not addr:
            continue
        hit = _addr_uniq_city(addr)      # 地址必须唯一指向一座城市，多义/无法解析一律丢弃
        if not hit:
            continue
        if target_city and hit[0] != target_city:
            continue
        wallets.append((addr, int(r["c"] or 0)))

    # --- 累计换电次数 / 累计骑行距离（按用户所属区域，全量历史）
    lw = "o.is_del=0 AND u.is_del=0" + _oem_where(oem_ids, "o")
    lp = ()
    if ulike:
        lw += " AND u.city LIKE %s"
        lp = (ulike,)
    lrows = db.query_fast(
        f"SELECT COALESCE(NULLIF(u.area,''),'未知') area, COUNT(*) cnt, COALESCE(SUM(o.mileage),0) mi "
        f"FROM t_exchange_order o JOIN t_user u ON o.take_user_id=u.id "
        f"WHERE {lw} AND u.area<>'' GROUP BY area ORDER BY cnt DESC LIMIT 30", lp)

    # --- 今日单量 / 收入：订单 join 用户取区（今日时间窗已收窄，性能可控）
    ow = "o.is_del=0 AND u.is_del=0" + _oem_where(oem_ids, "o")
    op = ()
    if ulike:
        ow += " AND u.city LIKE %s"
        op = (ulike,)
    of = _flt(args, {"city": "u.city", "area": "u.area", "time": "o.create_time",
                     "agency_id": "o.agency_id", "battery_product_id": "o.battery_product_id",
                     "user_phone": "o.take_user_phone", "device_sn": "o.bike_sn"})
    if of:
        ow += of.and_clause()
    orows = db.query_fast(
        f"SELECT COALESCE(NULLIF(u.area,''),'未知') area, COUNT(*) cnt, "
        f"COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
        f"FROM t_exchange_order o JOIN t_user u ON o.take_user_id=u.id "
        f"WHERE {ow} AND o.create_time>{today} AND o.create_time<={now} "
        f"GROUP BY area ORDER BY cnt DESC LIMIT 30", op)

    areas = sorted(set(list(umap) + list(exmap) + list(rmap) + list(smap) + list(cabmap)
                       + list(vehmap) + [r["area"] for r in orows] + [r["area"] for r in lrows]))
    out = []
    for area in areas:
        o = next((r for r in orows if r["area"] == area), None)
        l = next((r for r in lrows if r["area"] == area), None)
        wh = sum(c for addr, c in wallets if _addr_uniq_area(addr) == area)
        out.append({
            "area": area,
            "users": umap.get(area, 0),
            "retained_users": rmap.get(area, 0),
            "sites_opened": smap.get(area, 0),
            "batteries": cabmap.get(area, 0) + vehmap.get(area, 0) + wh,
            "orders_total": int((l or {}).get("cnt") or 0),
            "mileage_total": float((l or {}).get("mi") or 0),   # 单位：米
            "exchanges": exmap.get(area, 0),
            "orders_today": int((o or {}).get("cnt") or 0),
            "income_today": round(float((o or {}).get("fee") or 0), 2),
        })
    out.sort(key=lambda x: (-(x["users"]), -(x["orders_today"])))
    return out[:15]


def dist(oem_ids=None, city=None, args=None):
    """柜机类型分布 / 网点类型分布 / 网点状态分布 / 电池状态分布（在线·离线·报废）"""
    ulike = _city_like(city)

    # --- 柜机类型分布（柜 device_type 型号）
    exw = "e.is_del=0" + _oem_where(oem_ids, "e")
    exp = ()
    if ulike:
        # 只按所属网点的城市过滤：若叠加 e.last_location_address 匹配，
        # 会把网点在杭州/广州、但定位地址文本里含"深圳"的柜机算进来，导致筛选某市时串入他城区域
        exw += " AND s.city LIKE %s"
        exp = (ulike,)
    exf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "e.agency_id",
                      "site_id": "e.site_id", "brand_id": "e.brand_id", "device_sn": "e.device_sn"})
    if exf:
        exw += exf.and_clause()
    types = db.query_fast(
        f"SELECT e.device_type_id tid, COUNT(*) c, "
        f"COALESCE(NULLIF(d.device_product_model_name,''), d.device_product_name, '未知类型') name "
        f"FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        f"LEFT JOIN t_device_type d ON d.id=e.device_type_id "
        f"WHERE {exw} GROUP BY e.device_type_id, name ORDER BY c DESC LIMIT 10", exp)

    # --- 网点类型分布 / 网点状态分布（t_site）
    sw = "s.is_del=0" + _oem_where(oem_ids, "s")
    sp = ()
    if ulike:
        sw += " AND s.city LIKE %s"
        sp = (ulike,)
    stypes = db.query_fast(
        f"SELECT s.type t, COUNT(*) c FROM t_site s WHERE {sw} GROUP BY s.type ORDER BY c DESC", sp)
    sstats = db.query_fast(
        f"SELECT COALESCE(NULLIF(s.audit_progress,''),'unknown') p, COUNT(*) c "
        f"FROM t_site s WHERE {sw} GROUP BY p", sp)

    # --- 电池状态分布：在线 / 离线 / 报废
    btw = "b.is_del=0" + _oem_where(oem_ids, "b")
    btp = ()
    if ulike:
        btw += " AND b.last_location_address LIKE %s"
        btp = (ulike,)
    btf = _flt(args, BATTERY_COLUMNS)
    if btf:
        btw += btf.and_clause()
    bs = db.query_fast(
        f"SELECT COUNT(*) total, "
        f"SUM(CASE WHEN b.battery_status='scrap' THEN 1 ELSE 0 END) scrap, "
        f"SUM(CASE WHEN b.battery_status<>'scrap' AND b.online_status='online' THEN 1 ELSE 0 END) online, "
        f"SUM(CASE WHEN b.battery_status<>'scrap' AND (b.online_status IS NULL OR b.online_status<>'online') "
        f"THEN 1 ELSE 0 END) offline "
        f"FROM t_battery b WHERE {btw}", btp)[0]

    order = ["have_opened", "closed", "wait_open", "wait_install", "wait_delivery",
             "not_cooperation", "wait_audit", "wait_acceptance"]
    smap = {r["p"]: int(r["c"] or 0) for r in sstats}
    site_status = [{"key": k, "name": cn(AUDIT_PROGRESS_CN, k), "count": smap.pop(k, 0)} for k in order]
    site_status += [{"key": k, "name": cn(AUDIT_PROGRESS_CN, k, UNKNOWN_CN), "count": c}
                    for k, c in sorted(smap.items(), key=lambda x: -x[1])]

    site_types = sorted(
        [{"key": str(r["t"]), "name": SITE_TYPE_CN.get(int(r["t"] or 0), f"{r['t']} 类"),
          "count": int(r["c"] or 0)} for r in stypes],
        key=lambda x: -x["count"])

    return {
        "exchange_types": [{"name": r["name"], "count": int(r["c"] or 0)} for r in types],
        "exchange_total": sum(int(r["c"] or 0) for r in types),
        "site_types": site_types,
        "site_total": sum(x["count"] for x in site_types),
        "site_status": site_status,
        "battery_status": [
            {"key": "online", "name": "在线", "count": int(bs["online"] or 0)},
            {"key": "offline", "name": "离线", "count": int(bs["offline"] or 0)},
            {"key": "scrap", "name": "报废", "count": int(bs["scrap"] or 0)},
        ],
        "battery_total": int(bs["total"] or 0),
    }


def trend(oem_ids=None, city=None, months=12, args=None):
    """近 N 月趋势：换电单量 / 收入 / 活跃用户（按城市过滤 + 统一维度筛选）"""
    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    params = ()
    if _city_like(city):
        ow += " AND o.t_city_name LIKE %s"
        params = (_city_like(city),)
    of = _flt(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()
    start = _now_ms() - months * 30 * DAY_MS
    rows = db.query_fast(
        f"SELECT DATE_FORMAT(FROM_UNIXTIME(o.create_time/1000), '%%Y-%%m') ym, "
        f"COUNT(*) cnt, COUNT(DISTINCT o.take_user_id) users, "
        f"COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
        f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{start} "
        f"GROUP BY ym ORDER BY ym", params)
    return [{
        "month": r["ym"],
        "exchange_count": int(r["cnt"] or 0),
        "active_users": int(r["users"] or 0),
        "fee": round(float(r["fee"] or 0), 2),
    } for r in rows]


def top_cities(oem_ids=None, days=30, args=None, city=None):
    """换电排行 Top 5（近 N 天）：
    未选城市 → 全国城市排行；已选城市 → 该城市内的区域排行（保证不跨城）。"""
    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    of = _flt(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()
    start = _now_ms() - days * DAY_MS
    ulike = _city_like(city)
    if ulike:
        rows = db.query_fast(
            f"SELECT COALESCE(NULLIF(u.area,''),'未知区域') city, COUNT(*) cnt, "
            f"COUNT(DISTINCT o.take_user_id) users, "
            f"COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
            f"FROM t_exchange_order o JOIN t_user u ON o.take_user_id=u.id "
            f"WHERE {ow} AND o.create_time>%s AND u.city LIKE %s "
            f"GROUP BY city ORDER BY cnt DESC LIMIT 5", (start, ulike))
    else:
        rows = db.query_fast(
            f"SELECT COALESCE(NULLIF(o.t_city_name,''),'未知城市') city, COUNT(*) cnt, "
            f"COUNT(DISTINCT o.take_user_id) users, "
            f"COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
            f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{start} "
            f"GROUP BY city ORDER BY cnt DESC LIMIT 5")
    return [{
        "city": r["city"],
        "orders": int(r["cnt"] or 0),
        "users": int(r["users"] or 0),
        "fee": round(float(r["fee"] or 0), 2),
    } for r in rows]


def hourly(oem_ids=None, city=None, args=None):
    """今日 / 昨日逐小时换电对比（单量 + 收入），供大屏小趋势图使用"""
    ow = "o.is_del=0" + _oem_where(oem_ids, "o")
    params = ()
    if _city_like(city):
        ow += " AND o.t_city_name LIKE %s"
        params = (_city_like(city),)
    of = _flt(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()
    today = _today_start_ms()
    now = _now_ms()
    y_start = today - DAY_MS
    rows = db.query_fast(
        f"SELECT CASE WHEN o.create_time>{today} THEN 0 ELSE 1 END d, "
        f"HOUR(FROM_UNIXTIME(o.create_time/1000)) h, "
        f"COUNT(*) cnt, COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
        f"FROM t_exchange_order o WHERE {ow} AND o.create_time>{y_start} AND o.create_time<={now} "
        f"GROUP BY d, h", params)
    t_cnt = [0] * 24
    t_fee = [0.0] * 24
    y_cnt = [0] * 24
    y_fee = [0.0] * 24
    for r in rows:
        try:
            h = int(r["h"])
        except (TypeError, ValueError):
            continue
        if h < 0 or h > 23:
            continue
        if int(r["d"] or 0) == 0:
            t_cnt[h] += int(r["cnt"] or 0)
            t_fee[h] += float(r["fee"] or 0)
        else:
            y_cnt[h] += int(r["cnt"] or 0)
            y_fee[h] += float(r["fee"] or 0)
    cur_hour = time.localtime(now / 1000).tm_hour
    return {
        "hours": ["%02d:00" % h for h in range(24)],
        "cur_hour": cur_hour,
        "today": {"count": t_cnt, "fee": [round(x, 2) for x in t_fee]},
        "yesterday": {"count": y_cnt, "fee": [round(x, 2) for x in y_fee]},
        "totals": {
            "today_count": sum(t_cnt),
            "today_fee": round(sum(t_fee), 2),
            "yesterday_count": sum(y_cnt),
            "yesterday_fee": round(sum(y_fee), 2),
            "yesterday_to_now_count": sum(y_cnt[:cur_hour + 1]),
            "yesterday_to_now_fee": round(sum(y_fee[:cur_hour + 1]), 2),
        },
    }


# ================= 大屏扩展模块（销售/网点/里程/仓位/城市地图） =================
_PORT_RE = re.compile(r"(\d{1,3})\s*(?:仓|口|门|格|位|仓门)")


def top_packages(oem_ids=None, city=None, days=30, args=None, limit=5):
    """销售套餐 TOP5：按用户开通的换电套餐名称统计销量（t_user_exchange_rent）"""
    ulike = _city_like(city)
    w = "r.is_del=0" + _oem_where(oem_ids, "r")
    params = ()
    if ulike:
        w += " AND u.city LIKE %s"
        params = (ulike,)
    start = _now_ms() - days * DAY_MS
    w += f" AND r.create_time>{start}"
    rows = db.query_fast(
        f"SELECT COALESCE(NULLIF(r.package_name,''),'未知套餐') name, "
        f"COUNT(*) cnt, COUNT(DISTINCT r.user_id) users, "
        f"COALESCE(SUM(r.power_fee),0) fee "
        f"FROM t_user_exchange_rent r JOIN t_user u ON u.id=r.user_id AND u.is_del=0 "
        f"WHERE {w} GROUP BY name ORDER BY cnt DESC LIMIT {limit}", params)
    return {
        "days": days,
        "note": f"按用户开通的换电套餐名称统计（近 {days} 天）",
        "items": [{"name": r["name"], "count": int(r["cnt"] or 0),
                   "users": int(r["users"] or 0), "fee": round(float(r["fee"] or 0), 2)} for r in rows],
    }


def top_sites(oem_ids=None, city=None, days=30, args=None, limit=5):
    """换电网点 TOP5（近 N 天换电单量） / 网点销冠 TOP5（近 N 天换电收入）"""
    ulike = _city_like(city)
    w = "o.is_del=0" + _oem_where(oem_ids, "o")
    params = ()
    if ulike:
        w += " AND o.t_city_name LIKE %s"
        params = (ulike,)
    of = _flt(args, ORDER_COLUMNS)
    if of:
        w += of.and_clause()
    start = _now_ms() - days * DAY_MS
    rows = db.query_fast(
        f"SELECT COALESCE(NULLIF(o.site_name,''),'未知网点') name, "
        f"COUNT(*) cnt, COUNT(DISTINCT o.take_user_id) users, "
        f"COALESCE(SUM(o.real_pay_price),0)+COALESCE(SUM(o.expend_power_fee),0) fee "
        f"FROM t_exchange_order o WHERE {w} AND o.create_time>{start} "
        f"GROUP BY name ORDER BY cnt DESC LIMIT 30", params)
    items = [{"name": r["name"], "count": int(r["cnt"] or 0), "users": int(r["users"] or 0),
              "fee": round(float(r["fee"] or 0), 2)} for r in rows]
    return {
        "days": days,
        "note": f"近 {days} 天换电订单聚合",
        "by_orders": items[:limit],
        "by_fee": sorted(items, key=lambda x: -x["fee"])[:limit],
    }


def top_riders(oem_ids=None, city=None, days=90, args=None, limit=5):
    """骑行里程 TOP5 消费者：按手机号汇总里程（t_exchange_order.mileage，单位米）"""
    ulike = _city_like(city)
    w = ("o.is_del=0 AND o.take_user_phone IS NOT NULL AND o.take_user_phone<>''"
         + _oem_where(oem_ids, "o"))
    params = ()
    if ulike:
        w += " AND o.t_city_name LIKE %s"
        params = (ulike,)
    of = _flt(args, ORDER_COLUMNS)
    if of:
        w += of.and_clause()
    start = _now_ms() - days * DAY_MS
    rows = db.query_fast(
        f"SELECT o.take_user_phone phone, COUNT(*) cnt, "
        f"COALESCE(SUM(o.mileage),0) mi "
        f"FROM t_exchange_order o WHERE {w} AND o.create_time>{start} "
        f"GROUP BY phone ORDER BY mi DESC LIMIT {limit}", params)
    return {
        "days": days,
        "items": [{"phone": r["phone"], "count": int(r["cnt"] or 0),
                   "km": round(float(r["mi"] or 0) / 1000.0, 1)} for r in rows],
    }


def cabinet_ports(oem_ids=None, city=None, args=None):
    """换电柜仓位数分布：以 cb_exchange_store 实际仓口数按柜聚合后分桶

    口径：一台柜的仓口数 = 该柜未删除仓位记录数（cb_exchange_store）。
    不再从型号名称解析（如 DUDU-CR42A1 / DD-8006OR-N01 等型号名不含「口/仓」，
    按名称解析会把绝大多数柜机落入「其他/未标注」，导致四口柜/六口柜数量严重偏小）。
    """
    ulike = _city_like(city)
    exw = "e.is_del=0" + _oem_where(oem_ids, "e")
    exp = ()
    if ulike:
        exw += " AND s.city LIKE %s"
        exp = (ulike,)
    exf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "e.agency_id",
                      "site_id": "e.site_id", "brand_id": "e.brand_id", "device_sn": "e.device_sn"})
    if exf:
        exw += exf.and_clause()
    rows = db.query_fast(
        "SELECT cnt, COUNT(*) cab FROM ("
        "SELECT e.id eid, COUNT(st.id) cnt "
        "FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        "LEFT JOIN t_exchange_store st ON st.exchange_id=e.id AND st.is_del=0 "
        f"WHERE {exw} GROUP BY e.id) t GROUP BY cnt ORDER BY cnt", exp)
    buckets = {}
    unknown = 0
    for r in rows:
        ports = int(r["cnt"] or 0)
        c = int(r["cab"] or 0)
        if ports > 0:
            b = buckets.setdefault(ports, {"ports": ports, "name": f"{ports} 口柜", "count": 0, "models": []})
            b["count"] += c
        else:
            unknown += c
    items = [buckets[k] for k in sorted(buckets.keys())]
    total = sum(x["count"] for x in items)
    if unknown > 0:
        items.append({"ports": 0, "name": "其他/未标注", "count": unknown, "models": []})
        total += unknown
    for x in items:
        x["ratio"] = round(x["count"] * 100.0 / total, 1) if total else 0.0
    # 型号分布：仅作辅助明细，不参与口数分桶
    models = []
    try:
        mrows = db.query_fast(
            "SELECT COALESCE(NULLIF(d.device_product_model_name,''), d.device_product_name, '未知型号') name, "
            "COUNT(*) c "
            "FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
            "LEFT JOIN t_device_type d ON d.id=e.device_type_id "
            f"WHERE {exw} GROUP BY name ORDER BY c DESC LIMIT 12", exp)
        models = [{"name": r["name"] or "未知型号", "count": int(r["c"] or 0)} for r in mrows]
    except Exception:
        models = []
    stores = sum(x["ports"] * x["count"] for x in items if x["ports"])
    return {"total": total, "stores": stores, "items": items, "models": models}


def ops_cities(oem_ids=None, args=None):
    """运营城市数量：已建网点城市 ∪ 产生换电订单城市（去省市后缀归一）"""
    sw = "s.is_del=0 AND s.city IS NOT NULL AND s.city<>''" + _oem_where(oem_ids, "s")
    sf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "s.agency_id", "site_id": "s.id"})
    if sf:
        sw += sf.and_clause()
    srows = db.query_fast(f"SELECT DISTINCT s.city city FROM t_site s WHERE {sw}")
    ow = "o.is_del=0 AND o.t_city_name IS NOT NULL AND o.t_city_name<>''" + _oem_where(oem_ids, "o")
    of = _flt(args, ORDER_COLUMNS)
    if of:
        ow += of.and_clause()
    orows = db.query_fast(f"SELECT DISTINCT o.t_city_name city FROM t_exchange_order o WHERE {ow}")
    names = {}
    for r in list(srows) + list(orows):
        raw = str(r["city"] or "").strip()
        core = _city_core(raw)
        if not core or core == "未知":
            continue
        if core not in names or len(raw) > len(names[core]):
            names[core] = raw
    return {
        "count": len(names),
        "site_cities": len({_city_core(r["city"]) for r in srows if _city_core(r["city"]) not in ("", "未知")}),
        "order_cities": len({_city_core(r["city"]) for r in orows if _city_core(r["city"]) not in ("", "未知")}),
        "cities": [{"core": k, "city": v} for k, v in sorted(names.items(), key=lambda x: x[1])],
    }


_CITY_TOKEN = re.compile(r"([\u4e00-\u9fa5]{2,10}?(?:市|自治州|地区|盟))")


def _addr_uniq_city(addr):
    """地址文本 -> (城市 core, 展示名)：仅当地址能唯一确定城市时返回，否则 None。

    旧实现把城市 core 当作子串在地址里做包含匹配，一条地址同时出现两座城市
    （如“自深圳仓调拨至东莞网点”）时会被重复计入多城，产生跨城串数据；
    这里要求解析结果唯一，多义或无法解析一律丢弃（宁缺毋滥，绝不串城）。
    """
    s = str(addr or "").strip()
    if not s:
        return None
    found = {}
    for m in _CITY_TOKEN.finditer(s):
        raw = _PROVINCE_PREFIX.sub("", m.group(1)).strip()
        if not raw:
            # 直辖市（北京市/上海市/天津市/重庆市）剥前缀后为空，回退原名
            raw = m.group(1).strip()
        core = _city_core(raw)
        if core and core != "未知" and len(core) >= 2:
            found.setdefault(core, raw)
    if len(found) == 1:
        core = next(iter(found))
        return core, found[core]
    return None


_AREA_TOKEN = re.compile(r"([\u4e00-\u9fa5]{2,12}?(?:区|县|旗))")
_AREA_GENERIC = ("城区", "地区", "市区", "郊区", "新区", "开发区", "矿区", "辖区")


def _area_of_token(tok):
    """行政区 token -> 区县名（剥省市前缀后取'市'之后片段：广东省深圳市宝安区 -> 宝安区）"""
    tok = _PROVINCE_PREFIX.sub("", str(tok or "")).strip()
    if "市" in tok:
        tok = tok.rsplit("市", 1)[1]
    return tok.strip()


def _addr_uniq_area(addr):
    """地址文本 -> 区县名：仅当能唯一确定时返回，否则 None（避免跨区串数据）。"""
    s = str(addr or "").strip()
    if not s:
        return None
    found = {}
    for m in _AREA_TOKEN.finditer(s):
        name = _area_of_token(m.group(1))
        if not name or name in _AREA_GENERIC:
            continue
        found.setdefault(name.replace("县", "区").replace("旗", "区"), name)
    if len(found) == 1:
        return next(iter(found.values()))
    return None


def map_dist(oem_ids=None, args=None):
    """中国地图城市分布：换电柜 / 网点 / 用户 / 电池（按城市归一聚合）

    口径（P0-1 / P0-2）：
      - 同时返回「全部」与「实际留存」两套口径，前端 bsMap 可一键切换：
          换电柜：全部 = 未删柜机；留存 = 未删且所属网点已开业(audit_progress='have_opened')
          网点  ：全部 = 未删网点；留存 = 未删且已开业
          用户  ：全部 = 未删用户；留存 = 未删且存在 working / owe_rent 协议（按用户去重）
          电池  ：全部 = 未删电池；留存 = 未删且 battery_status<>'scrap'（在网）
      - 电池城市归属改为三路结构化（柜内 / 车用 / 仓库），不再用 last_location_address
        在任意城市间做模糊匹配（原实现会把其他城市的柜机/区域串入，见 ROADMAP P0-2）。
    """
    degraded = []

    def _q(sql, tag, label):
        """单路查询容错：断库且无可用缓存时该路返回空并记降级，避免整图 500。"""
        try:
            rows = db.query_fast(sql, cache_tag=tag)
        except Exception as e:  # noqa: BLE001
            degraded.append(label)
            logger.warning("map_dist %s 查询失败: %s", label, e)
            return []
        if db.FALLBACK and not rows and label not in degraded:
            # 业务库不可达且该口径无可用缓存（db.query 已按空结果降级）
            degraded.append(label)
            logger.warning("map_dist %s 断库且无缓存，按空口径降级", label)
        return rows

    exw = "e.is_del=0 AND s.city IS NOT NULL AND s.city<>''" + _oem_where(oem_ids, "e")
    exf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "e.agency_id"})
    if exf:
        exw += exf.and_clause()
    exrows = _q(
        f"SELECT s.city city, COUNT(*) c_all, "
        f"SUM(CASE WHEN s.audit_progress='have_opened' THEN 1 ELSE 0 END) c_ret "
        f"FROM t_exchange e LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        f"WHERE {exw} GROUP BY city /* v2-citynorm */",
        "bigscreen.map_dist.exchanges.v2", "换电柜")

    sw = "s.is_del=0 AND s.city IS NOT NULL AND s.city<>''" + _oem_where(oem_ids, "s")
    sf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "s.agency_id", "site_id": "s.id"})
    if sf:
        sw += sf.and_clause()
    srows = _q(
        f"SELECT s.city city, COUNT(*) c_all, "
        f"SUM(CASE WHEN s.audit_progress='have_opened' THEN 1 ELSE 0 END) c_ret "
        f"FROM t_site s WHERE {sw} GROUP BY city /* v2-citynorm */",
        "bigscreen.map_dist.sites.v2", "网点")

    uw = "u.is_del=0 AND u.city IS NOT NULL AND u.city<>''" + _oem_where(oem_ids, "u")
    uf = _flt(args, USER_COLUMNS)
    if uf:
        uw += uf.and_clause()
    urows = _q(
        f"SELECT u.city city, COUNT(DISTINCT u.id) c_all, "
        f"COUNT(DISTINCT CASE WHEN a.status IN ('working','owe_rent') THEN u.id END) c_ret "
        f"FROM t_user u LEFT JOIN t_exchange_agreement a ON a.user_id=u.id AND a.is_del=0 "
        f"WHERE {uw} GROUP BY u.city /* v2-citynorm */",
        "bigscreen.map_dist.users.v2", "用户")

    btw = "b.is_del=0" + _oem_where(oem_ids, "b")
    btf = _flt(args, BATTERY_COLUMNS)
    if btf:
        btw += btf.and_clause()
    # 路 1 柜内电池：经实时上报柜机 SN 关联柜机 -> 所属网点城市（结构化）
    cabrows = _q(
        f"SELECT s.city city, COUNT(*) c_all, "
        f"SUM(CASE WHEN b.battery_status<>'scrap' THEN 1 ELSE 0 END) c_ret "
        f"FROM t_battery b "
        f"JOIN t_exchange e ON e.device_sn=b.last_upload_exchange_sn AND e.is_del=0 "
        f"LEFT JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        f"WHERE {btw} AND b.battery_status<>'using' "
        f"AND b.last_upload_exchange_sn IS NOT NULL AND b.last_upload_exchange_sn<>'' "
        f"AND s.city IS NOT NULL AND s.city<>'' GROUP BY city /* v2-citynorm */",
        "bigscreen.map_dist.battery_cab.v2", "电池-柜内")
    # 路 2 车用电池：经车辆关联车辆所属网点城市（结构化）
    vehrows = _q(
        f"SELECT s.city city, COUNT(*) c_all, "
        f"SUM(CASE WHEN b.battery_status<>'scrap' THEN 1 ELSE 0 END) c_ret "
        f"FROM t_battery b JOIN t_bike k ON k.id=b.bike_id AND k.is_del=0 "
        f"LEFT JOIN t_site s ON s.id=k.site_id AND s.is_del=0 "
        f"WHERE {btw} AND b.battery_status='using' "
        f"AND s.city IS NOT NULL AND s.city<>'' GROUP BY city /* v2-citynorm */",
        "bigscreen.map_dist.battery_veh.v2", "电池-车用")
    # 路 3 运营仓库电池：无柜机/车辆关联，仅能依最后定位地址归属；
    #      解析结果必须唯一城市（多义/无法解析则丢弃，避免跨城串数据）
    whrows = _q(
        f"SELECT COALESCE(NULLIF(b.last_location_address,''),'') addr, "
        f"COUNT(*) c_all, SUM(CASE WHEN b.battery_status<>'scrap' THEN 1 ELSE 0 END) c_ret "
        f"FROM t_battery b WHERE {btw} AND b.battery_status<>'using' "
        f"AND (b.last_upload_exchange_sn IS NULL OR b.last_upload_exchange_sn='') "
        f"GROUP BY addr /* v2-citynorm */",
        "bigscreen.map_dist.battery_wh.v2", "电池-仓库")

    citymap = {}

    def _slot(city, core=None):
        core = core or _city_core(str(city or "").strip())
        if not core or core == "未知":
            return None
        name = str(city or "").strip()
        s = citymap.setdefault(core, {"city": name, "core": core,
                                      "exchanges": 0, "sites": 0, "users": 0, "batteries": 0,
                                      "r_exchanges": 0, "r_sites": 0, "r_users": 0, "r_batteries": 0})
        # 展示名优先「XX市」标准写法：同一城市的历史写法（如「天津城区」）不覆盖标准名
        cur = str(s["city"] or "")
        better = (name.endswith("市") and not cur.endswith("市")) or \
                 (name.endswith("市") == cur.endswith("市") and len(name) > len(cur))
        if better:
            s["city"] = name
        return s

    for r in exrows:
        s = _slot(r["city"])
        if s:
            s["exchanges"] += int(r["c_all"] or 0)
            s["r_exchanges"] += int(r["c_ret"] or 0)
    for r in srows:
        s = _slot(r["city"])
        if s:
            s["sites"] += int(r["c_all"] or 0)
            s["r_sites"] += int(r["c_ret"] or 0)
    for r in urows:
        s = _slot(r["city"])
        if s:
            s["users"] += int(r["c_all"] or 0)
            s["r_users"] += int(r["c_ret"] or 0)
    for rows in (cabrows, vehrows):
        for r in rows:
            s = _slot(r["city"])
            if s:
                s["batteries"] += int(r["c_all"] or 0)
                s["r_batteries"] += int(r["c_ret"] or 0)
    for r in whrows:
        hit = _addr_uniq_city(r["addr"])
        if not hit:
            continue
        core, name = hit
        s = _slot(name, core)
        if s:
            s["batteries"] += int(r["c_all"] or 0)
            s["r_batteries"] += int(r["c_ret"] or 0)

    items = sorted(citymap.values(), key=lambda x: (-(x["users"] + x["exchanges"]), x["city"]))
    items = items[:500]

    def _totals(pfx=""):
        return {
            "exchanges": sum(x[pfx + "exchanges"] for x in items),
            "sites": sum(x[pfx + "sites"] for x in items),
            "users": sum(x[pfx + "users"] for x in items),
            "batteries": sum(x[pfx + "batteries"] for x in items),
        }

    parts = sorted(set(degraded))
    return {
        "items": items,
        "city_count": len(items),
        "totals": _totals(),
        "totals_retained": _totals("r_"),
        "degraded": bool(parts),
        "degraded_parts": parts,
        "cache_fallback": bool(db.FALLBACK),
        "cache_time": db.FALLBACK_TIME,
    }


# ============================================================================
# 批次 2（P0-3 成功率 / P0-4 利用率与周转 / P0-5 单柜经济性 / P0-6 日汇总）
# 实库语义探测结论（2026-10-10，来源：各列分布实测）：
#   1) cb_exchange_order 的 take_status / back_status / exchange_status / pay_status /
#      check_status / exchange_error_status 全部停留在 init / created，exchange_error_code
#      近 30 天无值 → 不可用于成功率与失败原因；「换电完成」以 battery_status='back'
#      （取满电并归还空电，闭环完成）为准，'take' = 已取未还（未完成），空 = 未知。
#   2) cb_statistics_daily_exchange_order / _site / _exchange 三张日汇总表最新数据停在
#      2023-08-10（历史归档，未持续产出）→ 日汇总以实时订单表按天聚合为准，
#      历史表仅作 archive 只读对照，不编造续期数据。
#   3) 金额字段实测单位为「分」（如 battery_standard_rent 单均 ≈340 → 3.4 元），
#      本模块保留原始分字段并附 *_yuan 换算字段。
#   4) 柜位 / 在线数据取自快照表 cb_site_device_statistics（site_id 唯一，约 6700 行）。
# ============================================================================


def _yuan(v):
    """分 → 元（保留两位）"""
    try:
        return round(float(v or 0) / 100.0, 2)
    except (TypeError, ValueError):
        return 0.0


def _win(days, lo=1, hi=180):
    """标准化天数并返回起始毫秒"""
    days = max(int(lo), min(int(days or 7), int(hi)))
    return days, _now_ms() - days * DAY_MS


def _order_where(oem_ids, city, lo, args=None):
    like = _city_like(city)
    w = "o.is_del=0 AND o.create_time>=%s" + _oem_where(oem_ids, "o")
    p = [lo]
    if like:
        w += " AND o.site_city LIKE %s"
        p.append(like)
    f = _flt(args, ORDER_COLUMNS)
    if f:
        w += f.and_clause()
    return w, tuple(p)


def success_rate(oem_ids=None, city=None, days=7, args=None):
    """P0-3 换电成功率：闭环完成率 + 按日趋势 + 城市明细 + 失败原因占位

    口径：成功 = battery_status='back'；未完成 = 'take'；未知 = 空。
    失败原因：实库 exchange_error_code / exchange_error_message 近 30 天无值
    （字段未维护），返回空列表并附 fail_note，禁止编造原因分布。
    """
    days, lo = _win(days, 1, 90)
    w, p = _order_where(oem_ids, city, lo, args)

    tot = db.query_fast(
        f"SELECT COUNT(*) total, "
        f"SUM(CASE WHEN o.battery_status='back' THEN 1 ELSE 0 END) ok, "
        f"SUM(CASE WHEN o.battery_status='take' THEN 1 ELSE 0 END) un, "
        f"SUM(CASE WHEN o.battery_status IS NULL OR o.battery_status='' THEN 1 ELSE 0 END) unk, "
        f"COUNT(DISTINCT o.take_user_id) users, COUNT(DISTINCT o.site_id) sites "
        f"FROM t_exchange_order o WHERE {w}",
        p, cache_tag="bigscreen.success_rate.tot.p0v1")[0]

    trend = db.query_fast(
        f"SELECT DATE_FORMAT(FROM_UNIXTIME(o.create_time/1000),'%%Y-%%m-%%d') d, "
        f"COUNT(*) total, SUM(CASE WHEN o.battery_status='back' THEN 1 ELSE 0 END) ok "
        f"FROM t_exchange_order o WHERE {w} GROUP BY d ORDER BY d",
        p, cache_tag="bigscreen.success_rate.trend.p0v1")

    cities = db.query_fast(
        f"SELECT COALESCE(NULLIF(o.site_city,''),'未知') city, COUNT(*) total, "
        f"SUM(CASE WHEN o.battery_status='back' THEN 1 ELSE 0 END) ok "
        f"FROM t_exchange_order o WHERE {w} GROUP BY city ORDER BY total DESC LIMIT 20",
        p, cache_tag="bigscreen.success_rate.city.p0v1")

    total = int(tot["total"] or 0)
    ok = int(tot["ok"] or 0)
    tr = [{"date": r["d"], "total": int(r["total"] or 0),
           "success": int(r["ok"] or 0),
           "rate": round(int(r["ok"] or 0) * 100.0 / max(int(r["total"] or 0), 1), 2)}
          for r in trend]
    if tr:
        tr[-1]["in_transit"] = True  # 末日含取电未归还的在途单，成功率会自然回落
    return {
        "days": days,
        "total": total,
        "success": ok,
        "unfinished": int(tot["un"] or 0),
        "unknown": int(tot["unk"] or 0),
        "rate": round(ok * 100.0 / total, 2) if total else None,
        "users": int(tot["users"] or 0),
        "sites": int(tot["sites"] or 0),
        "trend": tr,
        "cities": [{"city": r["city"], "total": int(r["total"] or 0),
                    "success": int(r["ok"] or 0),
                    "rate": round(int(r["ok"] or 0) * 100.0 / max(int(r["total"] or 0), 1), 2)}
                   for r in cities],
        "lag_note": "末日含取电未归还的在途订单，末几日成功率偏低属在途滞后，非真实故障率",
        "fail_reasons": [],
        "fail_note": "实库 exchange_error_code / exchange_error_message 字段近期无值（未维护），失败原因分布待数据侧补齐",
        "definition": "成功 = 换电闭环完成（battery_status='back'）；未完成 = 已取未还（'take'）",
        "cache_fallback": bool(db.FALLBACK),
        "cache_time": db.FALLBACK_TIME,
    }


def utilization(oem_ids=None, city=None, days=7, args=None, low_threshold=5):
    """P0-4 设备利用率 / 电池周转率

    - 快照（cb_site_device_statistics，join 网点）：柜数、在线柜、仓位数、在柜电池
      → 在线率、柜位利用率、单柜电池配比
    - 近 N 天订单：单柜日均换电次数（分母取「在线柜」）、电池周转率（分母取在用电池）
    - 低效网点：日均单量 < low_threshold（默认 5 次/日，行业均值 10-20）的网点 ID 列表
    """
    days, lo = _win(days, 1, 90)
    like = _city_like(city)

    sw = "s.is_del=0" + _oem_where(oem_ids, "s")
    sp = []
    if like:
        sw += " AND s.city LIKE %s"
        sp.append(like)
    sf = _flt(args, {"city": "s.city", "area": "s.area", "agency_id": "s.agency_id", "site_id": "s.id"})
    if sf:
        sw += sf.and_clause()

    snap = None
    try:
        snap = db.query_fast(
            f"SELECT COUNT(*) sites, SUM(d.exchange_count) ex, "
            f"SUM(d.exchange_online_count) ex_on, SUM(d.store_count) st, "
            f"SUM(d.store_have) sh, SUM(d.store_low_power_battery_charge) low_chg "
            f"FROM cb_site_device_statistics d JOIN t_site s ON s.id=d.site_id "
            f"WHERE {sw}", tuple(sp), cache_tag="bigscreen.util.snap.p0v1")[0]
    except Exception as e:  # noqa: BLE001
        logger.warning("utilization 快照查询失败: %s", e)

    w, p = _order_where(oem_ids, city, lo, args)
    osum = db.query_fast(
        f"SELECT COUNT(*) orders, COUNT(DISTINCT o.site_id) act_sites, "
        f"COUNT(DISTINCT o.take_user_id) users FROM t_exchange_order o WHERE {w}",
        p, cache_tag="bigscreen.util.orders.p0v1")[0]

    bw = "b.is_del=0 AND b.battery_status='using'" + _oem_where(oem_ids, "b")
    bf = _flt(args, BATTERY_COLUMNS)
    if bf:
        bw += bf.and_clause()
    inuse = db.query_fast(f"SELECT COUNT(*) c FROM t_battery b WHERE {bw}",
                     cache_tag="bigscreen.util.batt.p0v1")[0]

    site_rows = db.query_fast(
        f"SELECT o.site_id, MAX(s.name) site_name, COUNT(*) orders "
        f"FROM t_exchange_order o LEFT JOIN t_site s ON s.id=o.site_id "
        f"WHERE {w} AND o.site_id IS NOT NULL GROUP BY o.site_id "
        f"ORDER BY orders ASC LIMIT 100",
        p, cache_tag="bigscreen.util.site_orders.p0v2")

    ex = int((snap or {}).get("ex") or 0)
    ex_on = int((snap or {}).get("ex_on") or 0)
    st = int((snap or {}).get("st") or 0)
    sh = int((snap or {}).get("sh") or 0)
    orders = int(osum["orders"] or 0)
    inuse_c = int(inuse["c"] or 0)

    low_eff = [{"site_id": r["site_id"], "site_name": r.get("site_name") or "",
                "orders": int(r["orders"] or 0),
                "orders_per_day": round(int(r["orders"] or 0) * 1.0 / days, 2)}
               for r in site_rows
               if int(r["orders"] or 0) * 1.0 / days < low_threshold]

    cities = db.query_fast(
        f"SELECT COALESCE(NULLIF(o.site_city,''),'未知') city, COUNT(*) orders, "
        f"COUNT(DISTINCT o.site_id) sites FROM t_exchange_order o WHERE {w} "
        f"GROUP BY city ORDER BY orders DESC LIMIT 20",
        p, cache_tag="bigscreen.util.city.p0v1")

    return {
        "days": days,
        "cabinets": ex,
        "cabinets_online": ex_on,
        "online_rate": round(ex_on * 100.0 / ex, 2) if ex else None,
        "sites": int((snap or {}).get("sites") or 0),
        "slots": st,
        "slots_used": sh,
        "slot_util": round(sh * 100.0 / st, 2) if st else None,
        "low_power_charging": int((snap or {}).get("low_chg") or 0),
        "battery_per_cabinet": round(sh * 1.0 / ex, 2) if ex else None,
        "orders": orders,
        "active_sites": int(osum["act_sites"] or 0),
        "users": int(osum["users"] or 0),
        "orders_per_cabinet_day": round(orders * 1.0 / max(ex_on, 1) / days, 2),
        "battery_turnover": round(orders * 1.0 / max(inuse_c, 1) / days, 2),
        "batteries_in_use": inuse_c,
        "low_threshold": low_threshold,
        "low_eff_sites": low_eff[:30],
        "low_eff_count": len(low_eff),
        "cities": [{"city": r["city"], "orders": int(r["orders"] or 0),
                    "sites": int(r["sites"] or 0)} for r in cities],
        "benchmarks": {
            "orders_per_cabinet_day": "10-20 次/柜/日（行业均值），50-100（理想）",
            "battery_turnover": "3-5 次/电池/日",
            "battery_per_cabinet": "1.2-1.5（柜位:电池）",
            "slot_util": "优秀 >70%，低效 <7%",
        },
        "definition": "在线率=在线柜/柜总数；柜位利用率=在柜电池/总仓位数；单柜日均=近 N 天订单/在线柜数/N",
        "degraded": snap is None,
        "cache_fallback": bool(db.FALLBACK),
        "cache_time": db.FALLBACK_TIME,
    }


def site_econ(oem_ids=None, city=None, days=30, args=None):
    """P0-5 单柜经济性：订单利润 / 电池租金 - 电费 - 场地分成 - 运维

    收入侧取换电订单表（profit_fee / battery_standard_rent / expend_power_fee /
    electric_subsidy_fee）；成本侧取费用账单表：网点柜机电费
    （costOut + exchange_electric_settlement）、落柜场地换电分成
    （profitOut + exchange_order）、运维（manageOut）。
    说明：费用账单表无城市/客户列，成本为整体口径（不按城市拆分），回本周期缺
    设备投入成本暂不计算。
    """
    days, lo = _win(days, 1, 180)
    w, p = _order_where(oem_ids, city, lo, args)

    rev = db.query_fast(
        f"SELECT COUNT(*) orders, SUM(o.profit_fee) profit, "
        f"SUM(o.battery_standard_rent) rent, SUM(o.expend_power_fee) user_power, "
        f"SUM(o.electric_subsidy_fee) subsidy, SUM(o.use_power) power "
        f"FROM t_exchange_order o WHERE {w}",
        p, cache_tag="bigscreen.econ.rev.p0v1")[0]

    cost = db.query_fast(
        f"SELECT "
        f"SUM(CASE WHEN b.expense_type='costOut' AND b.business_type='exchange_electric_settlement' "
        f"THEN b.fee ELSE 0 END) elec, "
        f"SUM(CASE WHEN b.expense_type='profitOut' AND b.business_type='exchange_order' "
        f"THEN b.fee ELSE 0 END) land, "
        f"SUM(CASE WHEN b.expense_type='manageOut' THEN b.fee ELSE 0 END) manage "
        f"FROM t_expense_bill b WHERE b.is_del=0 AND b.create_time>=%s"
        + _oem_where(oem_ids, "b"),
        (lo,), cache_tag="bigscreen.econ.cost.p0v2")[0]

    cities = db.query_fast(
        f"SELECT COALESCE(NULLIF(o.site_city,''),'未知') city, COUNT(*) orders, "
        f"SUM(o.profit_fee) profit, SUM(o.battery_standard_rent) rent "
        f"FROM t_exchange_order o WHERE {w} GROUP BY city ORDER BY profit DESC LIMIT 20",
        p, cache_tag="bigscreen.econ.city.p0v1")

    profit = _yuan(rev["profit"])
    rent = _yuan(rev["rent"])
    elec = _yuan(cost["elec"])
    land = _yuan(cost["land"])
    manage = _yuan(cost["manage"])

    # 城市口径成本分摊：费用账单表无城市列，按该城订单量占全国订单量比例估算
    cost_est = False
    if _city_like(city):
        _nat = db.query_fast(
            f"SELECT COUNT(*) c FROM t_exchange_order o WHERE o.is_del=0 "
            f"AND o.create_time>=%s" + _oem_where(oem_ids, "o"),
            (lo,), cache_tag="bigscreen.econ.nat.p0v1")[0]
        _nat_c = int(_nat["c"] or 0)
        if _nat_c:
            _k = int(rev["orders"] or 0) * 1.0 / _nat_c
            elec = round(elec * _k, 2)
            land = round(land * _k, 2)
            manage = round(manage * _k, 2)
            cost_est = True

    net = round(profit - elec - land, 2)

    # 每柜口径：在线柜数（快照，同 utilization）
    sw = "s.is_del=0" + _oem_where(oem_ids, "s")
    sp = []
    if _city_like(city):
        sw += " AND s.city LIKE %s"
        sp.append(_city_like(city))
    cab = 0
    try:
        row = db.query_fast(
            f"SELECT SUM(d.exchange_online_count) ex_on FROM cb_site_device_statistics d "
            f"JOIN t_site s ON s.id=d.site_id WHERE {sw}",
            tuple(sp), cache_tag="bigscreen.econ.cab.p0v1")[0]
        cab = int(row["ex_on"] or 0)
    except Exception as e:  # noqa: BLE001
        logger.warning("site_econ 柜数查询失败: %s", e)

    months = max(days, 1) / 30.0
    per_cab_month = round(net / max(cab, 1) / months, 2) if cab else None

    return {
        "days": days,
        "orders": int(rev["orders"] or 0),
        "revenue": {
            "order_profit_yuan": profit,
            "battery_rent_yuan": rent,
            "user_power_fee_yuan": _yuan(rev["user_power"]),
            "subsidy_yuan": _yuan(rev["subsidy"]),
        },
        "cost": {
            "electricity_yuan": elec,
            "land_share_yuan": land,
            "manage_yuan": manage,
        },
        "net_yuan": net,
        "power_kwh_raw": float(rev["power"] or 0),
        "cabinets_online": cab,
        "net_per_cabinet_month_yuan": per_cab_month,
        "payback_months": None,
        "cities": [{"city": r["city"], "orders": int(r["orders"] or 0),
                    "profit_yuan": _yuan(r["profit"]), "rent_yuan": _yuan(r["rent"])}
                   for r in cities],
        "cost_estimated": cost_est,
        "note": ("成本按该城订单量占全国比例分摊（费用账单表无城市列，属估算口径）；回本周期需设备投入成本，暂缺不计算"
                 if cost_est else
                 "成本取费用账单整体口径（该表无城市/客户列）；回本周期需设备投入成本，暂缺不计算"),
        "definition": "净额 = 订单利润 - 柜机电费 - 场地分成（补贴与租金为收入项，单列展示）",
        "cache_fallback": bool(db.FALLBACK),
        "cache_time": db.FALLBACK_TIME,
    }


def daily_summary(oem_ids=None, city=None, days=30, args=None):
    """P0-6 日汇总：实时订单按天聚合 + 历史归档表只读对照

    实时口径字段：单量、成功（back）、未完成（take）、活跃用户、活跃网点、
    用电量、订单利润、电池租金。
    archive：cb_statistics_daily_exchange_order 最近 10 日（实测停更于 2023-08-10），
    仅作对照，不参与趋势计算。
    """
    days, lo = _win(days, 1, 90)
    w, p = _order_where(oem_ids, city, lo, args)

    rows = db.query_fast(
        f"SELECT DATE_FORMAT(FROM_UNIXTIME(o.create_time/1000),'%%Y-%%m-%%d') d, "
        f"COUNT(*) total, SUM(CASE WHEN o.battery_status='back' THEN 1 ELSE 0 END) ok, "
        f"SUM(CASE WHEN o.battery_status='take' THEN 1 ELSE 0 END) un, "
        f"COUNT(DISTINCT o.take_user_id) users, COUNT(DISTINCT o.site_id) sites, "
        f"SUM(o.use_power) power, SUM(o.profit_fee) profit, SUM(o.battery_standard_rent) rent "
        f"FROM t_exchange_order o WHERE {w} GROUP BY d ORDER BY d",
        p, cache_tag="bigscreen.daily.live.p0v1")

    archives = []
    try:
        archives = db.query_fast(
            "SELECT statistics_date d, total_count, success_count, fail_count, refund_count, "
            "first_take_count, package_count, total_fee FROM cb_statistics_daily_exchange_order "
            "ORDER BY statistics_date DESC LIMIT 10",
            cache_tag="bigscreen.daily.archive.p0v1")
    except Exception as e:  # noqa: BLE001
        logger.warning("daily_summary 归档表查询失败: %s", e)

    items = []
    for r in rows:
        total = int(r["total"] or 0)
        ok = int(r["ok"] or 0)
        items.append({
            "date": r["d"], "total": total, "success": ok,
            "unfinished": int(r["un"] or 0),
            "rate": round(ok * 100.0 / total, 2) if total else None,
            "users": int(r["users"] or 0), "sites": int(r["sites"] or 0),
            "power": float(r["power"] or 0),
            "profit_yuan": _yuan(r["profit"]), "rent_yuan": _yuan(r["rent"]),
        })

    return {
        "days": days,
        "items": items,
        "day_count": len(items),
        "totals": {
            "total": sum(x["total"] for x in items),
            "success": sum(x["success"] for x in items),
            "profit_yuan": round(sum(x["profit_yuan"] for x in items), 2),
            "rent_yuan": round(sum(x["rent_yuan"] for x in items), 2),
        },
        "archive": [{"date": str(r["d"]), "total": int(r["total_count"] or 0),
                     "success": int(r["success_count"] or 0), "fail": int(r["fail_count"] or 0),
                     "refund": int(r["refund_count"] or 0), "first_take": int(r["first_take_count"] or 0),
                     "package": int(r["package_count"] or 0), "fee_yuan": _yuan(r["total_fee"])}
                    for r in archives],
        "archive_note": "cb_statistics_daily_exchange_order 实测最新数据停在 2023-08-10（未持续产出），仅作历史对照；日汇总以实时订单聚合为准",
        "cache_fallback": bool(db.FALLBACK),
        "cache_time": db.FALLBACK_TIME,
    }


# ==================== 设备·换电柜 / 电池 面板（大屏指挥迁移 + 电池运营监控） ====================
_BAT_ALARM_CN = {"hungry": "电池饿死", "unrecognized": "电池无法识别", "break_charge": "电池断充"}
_EX_ALARM_CN = {"smoke": "烟感告警", "flooded": "水浸告警", "slot": "仓位告警"}


_DEVICE_PANEL_CACHE = {"key": None, "at": 0.0, "data": None, "refreshing": False}
_DEVICE_PANEL_TTL = 600
_DEVICE_PANEL_MAX_STALE = 86400   # 进程重启后仍可先出旧快照再后台刷新（首访不再等约 90s）


def _device_panel_impl(oem_ids=None, args=None):
    """设备·换电柜 / 电池 大屏面板

    覆盖：KPI（大屏指挥迁移）、资产在线构成、换电柜/电池分类型告警数量、
    电池总览、紧急告警中心、电池全国分布（省份）、告警事项、紧急告警电池、
    柜内柜外分布、电池在线状态、上报时间分布、电量分布。
    全部取自实时主表，不随城市筛选变化（设备口径为全国）。
    """
    from collections import Counter
    ckey = ",".join(map(str, oem_ids or []))
    _cache = _DEVICE_PANEL_CACHE
    if _cache["data"] is None:
        # 进程重启后从本地磁盘缓存恢复上次快照（AnalyticDB 首访聚合约 90s，不能每次都等）
        try:
            from core import cache as _disk_cache
            snap, _ = _disk_cache.get("devpanel:v1:" + ckey)
            if snap and snap.get("data"):
                _cache["data"] = snap["data"]
                _cache["at"] = float(snap.get("at") or 0)
                _cache["key"] = ckey
        except Exception:  # noqa: BLE001
            pass
    if _cache["data"] is not None and _cache["key"] == ckey:
        _age = time.time() - _cache["at"]
        if _age < _DEVICE_PANEL_TTL:
            return _cache["data"]
        # 已过期但未超最大容忍时长：先返回旧数据，后台静默刷新（stale-while-revalidate）
        if _age < _DEVICE_PANEL_MAX_STALE and not _cache.get("refreshing"):
            _cache["refreshing"] = True

            def _refresh():
                try:
                    device_panel(oem_ids, args)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("设备面板后台刷新失败: %s", exc)
                finally:
                    _cache["refreshing"] = False

            threading.Thread(target=_refresh, daemon=True, name="devpanel-refresh").start()
            return _cache["data"]
    from core.metrics import alarm_summary, battery_distribution
    from core.finance_assets import assets_summary
    from core.battery_alarms import battery_alarms
    from core.cabinet_alarms import exchange_alarms

    # 五个重聚合彼此独立，做有限并发（AnalyticDB 并发度有限，5 路并发反而排队更慢，
    # 实测 2 路最优）。首访耗时由串行约 70s 降到 45s 上下。
    with ThreadPoolExecutor(max_workers=2) as _tp:
        _f_a = _tp.submit(assets_summary, oem_ids)
        _f_d = _tp.submit(battery_distribution, oem_ids)
        _f_l = _tp.submit(alarm_summary, oem_ids)
        _f_ba = _tp.submit(battery_alarms, oem_ids)
        _f_ea = _tp.submit(exchange_alarms, oem_ids)
        a = _f_a.result()
        dist = _f_d.result()
        al = _f_l.result() or {}
        ba = _f_ba.result() or []
        ea = _f_ea.result() or []
    ex, bt, bk, st = a["exchange"], a["battery"], a["bike"], a["site"]
    ab, ae = al.get("battery") or {}, al.get("exchange") or {}
    alls = list(ba) + list(ea)

    items_map, bat_cnt = {}, Counter()
    for x in alls:
        k = x.get("alarm_type") or "other"
        nm = x.get("alarm_name") or _BAT_ALARM_CN.get(k) or _EX_ALARM_CN.get(k) or k
        cur = items_map.setdefault(k, {"key": k, "name": nm, "count": 0,
                                       "level": x.get("level") or "high",
                                       "device": "电池" if x.get("device_type") == "battery" else "换电柜"})
        cur["count"] += 1
        if x.get("device_type") == "battery" and x.get("device_sn"):
            bat_cnt[x["device_sn"]] += 1
    alarm_items = sorted(items_map.values(), key=lambda v: -v["count"])
    alarm_total = sum(v["count"] for v in alarm_items)

    bat_info = {}
    for x in ba:
        sn = x.get("device_sn")
        if sn and sn not in bat_info:
            extra = x.get("extra") or {}
            bat_info[sn] = {"sn": sn,
                            "name": x.get("alarm_name") or "",
                            "address": extra.get("address") or "",
                            "time": x.get("time") or "",
                            "level": x.get("level") or ""}
    hot_batteries = []
    for sn, c in bat_cnt.most_common(10):
        info = bat_info.get(sn) or {}
        hot_batteries.append({"sn": sn, "count": c, "name": info.get("name") or "电池告警",
                              "address": info.get("address") or "-", "time": info.get("time") or "-"})

    # ---- 紧急告警中心：工单待处理 / 处理中 ----
    ww = "w.is_del=0" + _oem_where(oem_ids, "w")
    _r = db.query_fast(
        "SELECT SUM(CASE WHEN w.status='init' THEN 1 ELSE 0 END) pending, "
        "SUM(CASE WHEN w.status='doing' THEN 1 ELSE 0 END) doing, COUNT(*) total "
        "FROM t_work_order w WHERE " + ww)
    wr = _r[0] if _r else {}

    # ---- 今日行驶里程（订单 mileage，单位米） ----
    ow = "o.is_del=0"
    if oem_ids:
        ow += f" AND o.oem_id IN ({','.join(map(str, oem_ids))})"
    _r = db.query_fast(
        "SELECT COALESCE(SUM(o.mileage),0) mi FROM t_exchange_order o "
        "WHERE " + ow + " AND o.create_time>%s AND o.create_time<=%s",
        (_today_start_ms(), _now_ms()))
    mr = _r[0] if _r else {}

    # ---- 电池全国分布：柜内归属 + 车辆归属（按 t_site.province 汇总） ----
    bw = "b.is_del=0" + _oem_where(oem_ids, "b")
    prov = {}
    rows_in = db.query_fast(
        "SELECT s.province p, COUNT(*) c FROM t_battery b "
        "JOIN t_exchange e ON e.device_sn=b.last_upload_exchange_sn AND e.is_del=0 "
        "JOIN t_site s ON s.id=e.site_id AND s.is_del=0 "
        "WHERE " + bw + " AND s.province IS NOT NULL AND s.province<>'' GROUP BY s.province")
    rows_use = db.query_fast(
        "SELECT s.province p, COUNT(*) c FROM t_battery b "
        "JOIN t_bike k ON k.id=b.bike_id AND k.is_del=0 "
        "JOIN t_site s ON s.id=k.site_id AND s.is_del=0 "
        "WHERE " + bw + " AND b.battery_status='using' AND s.province IS NOT NULL AND s.province<>'' "
        "GROUP BY s.province")
    for r in list(rows_in) + list(rows_use):
        prov[r["p"]] = prov.get(r["p"], 0) + int(r["c"] or 0)
    provinces = [{"name": k, "count": v} for k, v in prov.items()]
    provinces.sort(key=lambda x: -x["count"])
    located = sum(p["count"] for p in provinces)
    other = int(dist.get("total") or 0) - located
    if other > 0:
        provinces.append({"name": "其他/未定位", "count": other})

    # ---- 上报时间分布（t_battery.last_upload_time 小时） ----
    hw = "b.is_del=0" + _oem_where(oem_ids, "b")
    hrows = db.query_fast(
        "SELECT HOUR(FROM_UNIXTIME(b.last_upload_time/1000)) h, COUNT(*) c FROM t_battery b "
        "WHERE " + hw + " AND b.last_upload_time>0 GROUP BY h ORDER BY h")
    hmap = {int(r["h"]): int(r["c"] or 0) for r in hrows if r["h"] is not None}
    report_hours = [{"name": f"{h}时", "count": hmap.get(h, 0)} for h in range(24)]

    # ---- 电池电量分布（最新一条上报的电量） ----
    uw = "u.is_del=0" + _oem_where(oem_ids, "u")
    pcase = ("CASE WHEN u.power IS NULL THEN '未知' WHEN CAST(u.power AS SIGNED)<=10 THEN '0-10' "
             "WHEN CAST(u.power AS SIGNED)<=20 THEN '11-20' WHEN CAST(u.power AS SIGNED)<=40 THEN '21-40' "
             "WHEN CAST(u.power AS SIGNED)<=60 THEN '41-60' WHEN CAST(u.power AS SIGNED)<=80 THEN '61-80' "
             "WHEN CAST(u.power AS SIGNED)<100 THEN '81-99' ELSE '100' END")
    prows = db.query_fast(
        "SELECT " + pcase + " b, COUNT(*) c FROM t_battery_last_upload u WHERE " + uw + " GROUP BY b")
    order_b = ["0-10", "11-20", "21-40", "41-60", "61-80", "81-99", "100", "未知"]
    pmap = {r["b"]: int(r["c"] or 0) for r in prows}
    power_buckets = [{"name": k + ("%" if k != "未知" else ""), "count": pmap.get(k, 0)}
                     for k in order_b if pmap.get(k, 0) > 0 or k != "未知"]

    # ---- 电池在线状态（在线 / 离线 / 报废） ----
    sw = "b.is_del=0" + _oem_where(oem_ids, "b")
    _r = db.query_fast(
        "SELECT SUM(CASE WHEN b.online_status='online' THEN 1 ELSE 0 END) onl, "
        "SUM(CASE WHEN b.online_status<>'online' OR b.online_status IS NULL THEN 1 ELSE 0 END) offl, "
        "SUM(CASE WHEN b.battery_status='scrap' THEN 1 ELSE 0 END) scrap FROM t_battery b WHERE " + sw)
    srow = _r[0] if _r else {}
    status_mix = [{"name": "在线", "count": int(srow.get("onl") or 0)},
                  {"name": "离线", "count": int(srow.get("offl") or 0)},
                  {"name": "报废", "count": int(srow.get("scrap") or 0)}]

    # ---- 电池状态分布：空闲中 / 充电中 / 放电中（最新上报 charging/discharge 位） ----
    fw = "u.is_del=0" + _oem_where(oem_ids, "u")
    _r = db.query_fast(
        "SELECT SUM(CASE WHEN LOWER(COALESCE(u.charging,''))='on' THEN 1 ELSE 0 END) chg, "
        "SUM(CASE WHEN LOWER(COALESCE(u.charging,''))<>'on' "
        "AND LOWER(COALESCE(u.discharge,''))='on' THEN 1 ELSE 0 END) dis, "
        "SUM(CASE WHEN LOWER(COALESCE(u.charging,''))<>'on' "
        "AND LOWER(COALESCE(u.discharge,''))<>'on' THEN 1 ELSE 0 END) idle "
        "FROM t_battery_last_upload u JOIN ("
        "SELECT battery_id, MAX(update_time) mt FROM t_battery_last_upload WHERE is_del=0 GROUP BY battery_id"
        ") m ON u.battery_id=m.battery_id AND u.update_time=m.mt WHERE " + fw)
    frow = _r[0] if _r else {}
    flow_mix = [{"name": "空闲中", "count": int(frow["idle"] or 0)},
                {"name": "充电中", "count": int(frow["chg"] or 0)},
                {"name": "放电中", "count": int(frow["dis"] or 0)}]

    # ---- 超出运营范围（电池超出运营区域事件：签约城市 vs 实时定位城市） ----
    oor_total, oor_batteries, oor_cities = 0, 0, []
    try:
        ew = "e.is_del=0 AND e.status='init' AND e.name='电池超出运营区域'"
        if oem_ids:
            ew += " AND e.oem_id IN (%s)" % ",".join(map(str, oem_ids))
        _r = db.query_fast("SELECT COUNT(*) c FROM t_monitor_ex_event e WHERE " + ew)
        oor_total = int((_r[0]["c"] if _r else 0) or 0)
        _r = db.query_fast(
            "SELECT COUNT(DISTINCT b.battery_sn) c FROM t_monitor_ex_event e "
            "JOIN t_monitor_ex_event_battery b ON b.ex_event_id=e.id AND b.is_del=0 WHERE " + ew)
        oor_batteries = int((_r[0]["c"] if _r else 0) or 0)
        _r = db.query_fast(
            "SELECT COALESCE(NULLIF(b.city,''),'未知') city, COUNT(*) c FROM t_monitor_ex_event e "
            "JOIN t_monitor_ex_event_battery b ON b.ex_event_id=e.id AND b.is_del=0 WHERE " + ew +
            " GROUP BY city ORDER BY c DESC LIMIT 8")
        oor_cities = [{"name": r["city"], "count": int(r["c"] or 0)} for r in (_r or [])]
    except Exception:
        pass

    # ---- 软件类告警（BMS 故障位，物联网库实时上报） ----
    soft_alarms, soft_meta = [], {}
    try:
        from core import iot_bms
        sn = iot_bms.snapshot() or {}
        soft_meta = {"ok": bool(sn.get("ok")), "error": sn.get("error"),
                     "source": sn.get("source") or "", "fetched_at": sn.get("fetched_at") or ""}
        for x in sn.get("classes") or []:
            soft_alarms.append({"name": x.get("name") or "", "count": int(x.get("batteries") or 0),
                                "records": int(x.get("records") or 0)})
        soft_alarms.sort(key=lambda v: -v["count"])
    except Exception as exc:  # noqa: BLE001
        soft_meta = {"ok": False, "error": str(exc)[:120], "source": "", "fetched_at": ""}

    # ---- 上报时间段饼图（按 4 小时归并 24 小时分布） ----
    seg_names = ["00-04时", "04-08时", "08-12时", "12-16时", "16-20时", "20-24时"]
    seg = [0] * 6
    for x in report_hours:
        h = int(str(x["name"]).replace("时", "") or 0)
        seg[min(h // 4, 5)] += int(x["count"] or 0)
    report_periods = [{"name": n, "count": c} for n, c in zip(seg_names, seg)]

    # 软件类 BMS 告警并入紧急告警事项
    for x in soft_alarms:
        if not x.get("name"):
            continue
        alarm_items.append({"key": "soft:" + x["name"], "name": x["name"], "count": int(x["count"] or 0),
                            "level": "high", "device": "电池", "soft": True})
    if soft_alarms:
        alarm_items.sort(key=lambda v: -v["count"])
        alarm_total = sum(v["count"] for v in alarm_items)

    bat_alarms = [{"key": k, "name": _BAT_ALARM_CN.get(k, k),
                   "count": int(ab.get(k) or 0)} for k in ("hungry", "unrecognized", "break_charge")]
    ex_alarms = [{"key": k, "name": _EX_ALARM_CN.get(k, k),
                  "count": int(ae.get(k) or 0)} for k in ("smoke", "flooded", "slot")]

    out = {
        "kpi": {
            "exchange_total": int(ex.get("total") or 0),
            "battery_total": int(dist.get("total") or bt.get("total") or 0),
            "exchange_online": int(ex.get("online") or 0),
            "exchange_offline": max(0, int(ex.get("total") or 0) - int(ex.get("online") or 0)),
            "battery_online": int(bt.get("online") or 0),
            "battery_offline": max(0, int(dist.get("offline") or (int(bt.get("total") or 0) - int(bt.get("online") or 0)))),
            "battery_fault": int(bt.get("fault") or 0),
            "bike_total": int(bk.get("total") or 0),
            "site_total": int(st.get("total") or 0),
            "alarm_total": int(ab.get("total") or 0) + int(ae.get("total") or 0),
        },
        "asset_mix": [{"name": "电池在线", "count": int(bt.get("online") or 0), "key": "b_on"},
                      {"name": "电池离线", "count": int(dist.get("offline") or 0), "key": "b_off"},
                      {"name": "机柜在线", "count": int(ex.get("online") or 0), "key": "e_on"},
                      {"name": "机柜离线", "count": max(0, int(ex.get("total") or 0) - int(ex.get("online") or 0)), "key": "e_off"}],
        "battery_alarms": bat_alarms,
        "exchange_alarms": ex_alarms,
        "battery_alarm_total": int(ab.get("total") or 0),
        "exchange_alarm_total": int(ae.get("total") or 0),
        "overview": {"battery_total": int(dist.get("total") or bt.get("total") or 0),
                     "battery_online": int(dist.get("online") or bt.get("online") or 0),
                     "battery_offline": int(dist.get("offline") or 0),
                     "mileage_today": round(float(mr["mi"] or 0) / 1000.0, 1)},
        "emergency": {"total": alarm_total,
                      "pending": int(wr["pending"] or 0),
                      "doing": int(wr["doing"] or 0)},
        "provinces": provinces,
        "alarm_items": alarm_items,
        "hot_batteries": hot_batteries,
        "location": {"inside": int(dist.get("inside") or 0), "outside": int(dist.get("outside") or 0)},
        "status_mix": status_mix,
        "flow_mix": flow_mix,
        "out_of_range": {"total": oor_total, "batteries": oor_batteries, "cities": oor_cities},
        "soft_alarms": soft_alarms,
        "soft_meta": soft_meta,
        "report_hours": report_hours,
        "report_periods": report_periods,
        "power_buckets": power_buckets,
        "inside_rule": dist.get("inside_rule") or "",
    }
    _DEVICE_PANEL_CACHE.update({"key": ckey, "at": time.time(), "data": out})
    try:
        from core import cache as _disk_cache
        _disk_cache.set("devpanel:v1:" + ckey, {"data": out, "at": _DEVICE_PANEL_CACHE["at"]})
    except Exception as exc:  # noqa: BLE001
        logger.warning("设备面板快照落盘失败(key=%s): %s", "devpanel:v1:" + ckey, exc)
    return out


_DEVICE_PANEL_EMPTY = {
    "kpi": {}, "asset_mix": [], "battery_alarms": [], "exchange_alarms": [],
    "battery_alarm_total": 0, "exchange_alarm_total": 0,
    "overview": {"battery_total": 0, "battery_online": 0, "battery_offline": 0, "mileage_today": 0.0},
    "emergency": {"total": 0, "pending": 0, "doing": 0},
    "provinces": [], "alarm_items": [], "hot_batteries": [],
    "location": {"inside": 0, "outside": 0}, "status_mix": [], "flow_mix": [],
    "out_of_range": {"total": 0, "batteries": [], "cities": []},
    "soft_alarms": [], "soft_meta": {}, "report_hours": [], "report_periods": [],
    "power_buckets": [], "inside_rule": "", "degraded": True,
}


def device_panel(oem_ids=None, args=None):
    """device_panel 的断库/异常兜底包装：算不出来时回退磁盘快照，仍无则返回空结构（不抛 502）。"""
    try:
        return _device_panel_impl(oem_ids, args)
    except Exception as exc:  # noqa: BLE001
        logger.warning("设备面板计算失败，尝试回退本地快照: %s", exc)
        ckey = ",".join(map(str, oem_ids or []))
        try:
            from core import cache as _disk_cache
            snap, _age = _disk_cache.get("devpanel:v1:" + ckey)
            if snap and snap.get("data"):
                return snap["data"]
        except Exception as exc2:  # noqa: BLE001
            logger.warning("设备面板快照回退失败: %s", exc2)
        return dict(_DEVICE_PANEL_EMPTY)
