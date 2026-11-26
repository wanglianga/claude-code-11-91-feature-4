"""本地样例数据：东站 A/B/C/D 四枪 + 四辆车 + A 枪 18:00-18:30 有效预约。

运行：python -m app.seed
幂等策略：直接 drop/create 全部表后重灌，仅用于本地演示与重置。
"""

import json
from datetime import datetime
from decimal import Decimal

from .database import engine, SessionLocal
from .enums import ReservationMode, ReservationStatus
from .models import (
    Base,
    Connector,
    FeeRule,
    GatewayControl,
    MockWallet,
    Reservation,
    ReservationEvent,
    Site,
    Vehicle,
)

# 固定在“周五”这一天（2026-11-27 为周五），演示统一使用朴素本地时间
FRIDAY = "2026-11-27"


def _dt(hm: str) -> datetime:
    return datetime.fromisoformat(f"{FRIDAY}T{hm}:00")


def seed() -> None:
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)

    db = SessionLocal()
    try:
        # ---------- 车辆 ----------
        v1 = Vehicle(
            name="沪A·11111 家用轿车（已持有 A 枪预约）",
            connector_type="CCS", max_power_kw=120, accessible=False,
        )
        v2 = Vehicle(
            name="沪B·22222 小型车（最大受电仅 60kW）",
            connector_type="CCS", max_power_kw=60, accessible=False,
        )
        v3 = Vehicle(
            name="沪C·33333 无障碍车辆（需无障碍车位）",
            connector_type="CCS", max_power_kw=100, accessible=True,
        )
        v4 = Vehicle(
            name="沪D·44444 长续航 SUV（请求 90kW 的第二位车主）",
            connector_type="CCS", max_power_kw=150, accessible=False,
        )
        db.add_all([v1, v2, v3, v4])
        db.flush()

        # ---------- 站点与枪口 ----------
        site = Site(name="东站充电站", location="东站地下停车场 B1 层西侧")
        db.add(site)
        db.flush()

        connectors = [
            Connector(site_id=site.id, code="A", connector_type="CCS",
                      rated_power_kw=120, accessible=True,
                      position_note="西侧 1 号位，靠通道，无障碍车位"),
            Connector(site_id=site.id, code="B", connector_type="CCS",
                      rated_power_kw=120, accessible=True,
                      position_note="西侧 2 号位，靠通道，无障碍车位"),
            Connector(site_id=site.id, code="C", connector_type="CCS",
                      rated_power_kw=60, accessible=False,
                      position_note="东侧靠墙，普通车位，额定仅 60kW"),
            Connector(site_id=site.id, code="D", connector_type="CHAdeMO",
                      rated_power_kw=120, accessible=False,
                      position_note="东侧柱后，CHAdeMO 接口，与 CCS 车辆不兼容"),
        ]
        db.add_all(connectors)
        db.flush()
        gun_a, gun_b = connectors[0], connectors[1]

        # ---------- A 枪 18:00-18:30 已存在的有效预约 ----------
        snapshot = {
            "mode": ReservationMode.CONNECTOR.value,
            "connector_id": gun_a.id,
            "connector_code": "A",
            "connector_type": "CCS",
            "min_power_kw": 90,
            "effective_power_kw": 120.0,
            "accessible": True,
            "promise": "锁定枪口 A，全程有效功率不低于 120kW",
        }
        existing = Reservation(
            ref="R-SEEDA01",
            vehicle_id=v1.id,
            site_id=site.id,
            mode=ReservationMode.CONNECTOR,
            status=ReservationStatus.CONFIRMED,
            start_at=_dt("18:00"),
            end_at=_dt("18:30"),
            min_power_kw=90,
            connector_id=gun_a.id,
            confirmation_snapshot=json.dumps(snapshot, ensure_ascii=False),
        )
        db.add(existing)
        db.flush()
        db.add(ReservationEvent(
            reservation_id=existing.id,
            event_type="CONFIRMED",
            detail=json.dumps({"snapshot": snapshot}, ensure_ascii=False),
        ))

        # ---------- 占位费收费规则 v1（确认时冻结，规则改版只增新版本） ----------
        rule = FeeRule(
            version="v1",
            hold_amount=Decimal("5.00"),
            free_cancel_minutes=30,
            no_show_grace_minutes=10,
            active=True,
            note="提前30分钟取消免收、开始后超10分钟未到场收5元爽约费、设备故障/站点改期免罚",
        )
        db.add(rule)

        # ---------- 模拟支付网关控制面 + 每辆车一个模拟钱包 ----------
        db.add(GatewayControl(id=1, auto_deliver=True, fail_next=""))
        for vid in (v1.id, v2.id, v3.id, v4.id):
            db.add(MockWallet(vehicle_id=vid, balance=Decimal("100.00"),
                              held_amount=Decimal("0.00")))

        db.commit()

        print("种子数据完成：")
        print(f"  站点: {site.name}（id={site.id}），枪口 A/B=120kW CCS，C=60kW CCS，D=120kW CHAdeMO")
        print(f"  车辆: V1 120kW / V2 60kW / V3 无障碍 100kW / V4 150kW（均为 CCS）")
        print(f"  预约: {existing.ref} 锁定 A 枪 {FRIDAY} 18:00-18:30")
        print("  => 18:00-18:10 的 90kW 请求：B 是唯一剩余合格容量")
        print("  占位费规则 v1：5 元；提前 30 分钟取消免收；开始后超 10 分钟未到场收爽约费；故障/改期免罚")
        print("  模拟网关默认自动送达成功回执；每辆车预置模拟钱包余额 100 元")
    finally:
        db.close()


def ensure_fee_baseline() -> None:
    """非空库（如旧版本升级、已持久化的数据卷）启动时幂等补齐占位费基线。

    只在缺失时创建收费规则 v1、网关控制面与每辆车的模拟钱包，
    不重置、不改写任何已有业务数据与财务流水。
    """
    from sqlalchemy import select

    db = SessionLocal()
    try:
        changed = False
        if db.query(FeeRule).count() == 0:
            db.add(FeeRule(
                version="v1",
                hold_amount=Decimal("5.00"),
                free_cancel_minutes=30,
                no_show_grace_minutes=10,
                active=True,
                note="提前30分钟取消免收、开始后超10分钟未到场收5元爽约费、设备故障/站点改期免罚",
            ))
            changed = True
        if db.get(GatewayControl, 1) is None:
            db.add(GatewayControl(id=1, auto_deliver=True, fail_next=""))
            changed = True
        for vehicle in db.scalars(select(Vehicle)).all():
            exists = db.scalars(
                select(MockWallet).where(MockWallet.vehicle_id == vehicle.id)
            ).one_or_none()
            if exists is None:
                db.add(MockWallet(vehicle_id=vehicle.id,
                                  balance=Decimal("100.00"),
                                  held_amount=Decimal("0.00")))
                changed = True
        if changed:
            db.commit()
            print("已幂等补齐占位费基线（规则 v1 / 网关控制面 / 模拟钱包）。")
    finally:
        db.close()


if __name__ == "__main__":
    seed()
