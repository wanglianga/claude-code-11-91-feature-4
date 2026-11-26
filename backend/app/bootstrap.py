"""容器启动引导：建表，仅在空库时灌入种子数据（重复执行安全，不重置已有数据）。

需要强制重置演示数据时运行：python -m app.seed
非空库（如旧版本升级沿用的数据卷）启动时，幂等补齐占位费规则/网关/钱包基线。
"""

from .database import SessionLocal, engine
from .models import Base, Site
from .seed import ensure_fee_baseline, seed


def bootstrap() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        if db.query(Site).count() == 0:
            db.close()
            seed()
        else:
            print("数据库已有数据，跳过种子灌入。")
    finally:
        db.close()
    # 无论空库还是升级库，都确保占位费基础数据齐备（缺失才补，不改写既有数据）
    ensure_fee_baseline()


if __name__ == "__main__":
    bootstrap()
