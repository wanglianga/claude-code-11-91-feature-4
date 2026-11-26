"""预约事件流写入工具（独立模块，避免服务间循环导入）。"""

import json

from sqlalchemy.orm import Session

from ..models import Reservation, ReservationEvent


def add_event(db: Session, reservation: Reservation, event_type: str, detail: dict) -> None:
    event = ReservationEvent(
        reservation_id=reservation.id,
        event_type=event_type,
        detail=json.dumps(detail, ensure_ascii=False, default=str),
    )
    reservation.events.append(event)
    db.add(event)
    # 显式刷新以生成 id/created_at，保证当次响应即可读到完整事件流
    db.flush()
