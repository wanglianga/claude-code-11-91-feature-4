from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import settings
from .routers import operations, payments, reservations, resources, search

app = FastAPI(
    title=settings.app_name,
    version="1.1.0",
    description=(
        "充电预约演示系统：固定枪口 / 资源池两种预约粒度、事务级容量重算、"
        "幂等确认与维护影响分析，并内置与充电电量无关的占位费流程"
        "（规则版本化、预授权/扣款/撤销/退款只追加流水、模拟支付网关回执幂等与乱序处理）。"
    ),
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(resources.router)
app.include_router(search.router)
app.include_router(reservations.router)
app.include_router(operations.router)
app.include_router(payments.router)


@app.get("/health", tags=["health"])
def health():
    return {"status": "ok"}
