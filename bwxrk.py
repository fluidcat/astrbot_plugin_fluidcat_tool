"""保卫向日葵：远程 Windows 游戏机的操作步骤。

每个步骤都是一个 async generator，执行过程中持续 yield 状态（文本或截图），
无法继续时抛 BwxrkStepError，由调用方决定怎么回显。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import aiohttp
import asyncssh
import wakeonlan
from ping3 import ping

from astrbot.core import logger
from astrbot.core.utils.io import download_image_by_url


@dataclass
class StepMsg:
    """步骤产出：一条文本状态，或一张截图的本地路径。"""

    text: str | None = None
    image: str | None = None


class BwxrkStepError(Exception):
    """步骤无法继续，str(e) 直接用于回显。"""


@dataclass
class BwxrkConfig:
    """目标 Windows 游戏机参数。"""

    ip: str = "192.168.3.7"
    port: int = 2085
    mac: str = "70:4D:7B:B2:AE:F7"
    broadcast: str = "192.168.3.255"
    ssh_port: int = 22
    ssh_user: str = "Administrator"
    ssh_pwd: str = "738864aa"
    launch_cmd: str = r"D:\develop\project_python\CVGameScript\remote_cli.bat -x -as"
    wake_wait: int = 60
    max_shots: int = 10
    max_interval: int = 60


class BwxrkService:
    """把每个步骤拆成独立的 async generator，命令与 llm_tool 共用。"""

    def __init__(self, config: BwxrkConfig | None = None) -> None:
        self.config = config or BwxrkConfig()

    def clamp_shots(self, count: int) -> int:
        """把截图张数限制在允许区间内。"""
        return max(1, min(int(count), self.config.max_shots))

    def clamp_interval(self, interval: int) -> int:
        """把截图间隔限制在允许区间内。"""
        return max(1, min(int(interval), self.config.max_interval))

    # ------------------------------------------------------------------
    # 步骤一：在线判活，离线则发 WOL 等待开机
    # ------------------------------------------------------------------
    async def wake(self, max_wait: int | None = None) -> AsyncGenerator[StepMsg, None]:
        cfg = self.config
        wait = max_wait or cfg.wake_wait

        if await asyncio.to_thread(ping, cfg.ip, timeout=2):
            yield StepMsg(text="Windows 在线")
            return

        yield StepMsg(text="Windows 离线，正在发送唤醒包")
        wakeonlan.wake(cfg.mac, host=cfg.broadcast)
        wakeonlan.wake(cfg.mac, host=cfg.ip)
        wakeonlan.wake(cfg.mac)
        yield StepMsg(text=f"已发送唤醒包，等待开机（最多 {wait} 秒）")

        if not await asyncio.to_thread(self._wait_ping, cfg.ip, wait, 2):
            raise BwxrkStepError(f"Windows 唤醒失败（{wait} 秒内未上线）")
        yield StepMsg(text="Windows 已上线")

    @staticmethod
    def _wait_ping(ip: str, max_wait: int, interval: int) -> bool:
        """同步轮询 ICMP，只会在工作线程里被调用。"""
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if ping(ip, timeout=2):
                return True
            time.sleep(interval)
        return False

    # ------------------------------------------------------------------
    # 步骤二：解锁（/unlock 只当触发器，判定以 /state 为准）
    # ------------------------------------------------------------------
    async def unlock(
        self, timeout: float = 30.0, interval: float = 1.0
    ) -> AsyncGenerator[StepMsg, None]:
        cfg = self.config
        base = f"http://{cfg.ip}:{cfg.port}"
        # 连接与读取分开计时：Windows 上"端口没开"要约 2.02s 才返回拒绝，
        # connect 给 3s 才能把它判为 ClientConnectorError 而不是超时。
        req_timeout = aiohttp.ClientTimeout(total=None, connect=3, sock_read=8)

        yield StepMsg(text="正在请求解锁")

        async with aiohttp.ClientSession(trust_env=False) as ses:
            data = None
            try:
                async with ses.post(f"{base}/unlock", timeout=req_timeout) as resp:
                    data = await resp.json()
            except TimeoutError as e:
                # 桌面切换期间响应可能晚到甚至丢失，而解锁其实已生效
                logger.warning(
                    f"unlock 请求超时（{type(e).__name__}），改为按 /state 判定"
                )
            except (aiohttp.ClientError, ValueError) as e:
                raise BwxrkStepError(f"解锁请求失败：{type(e).__name__}") from e

            if isinstance(data, dict):
                code = data.get("code")
                last = data.get("last") or {}
                # 服务端记录本身就说明动作已执行成功，比 locked 字段更可靠
                if code in ("ok", "already_unlocked") or last.get("ok"):
                    if not data.get("locked"):
                        yield StepMsg(text="已解锁")
                        return
                elif code:
                    raise BwxrkStepError(
                        data.get("message") or f"解锁失败：{code}"
                    )

            yield StepMsg(text="解锁响应未确认，正在按 /state 复核")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    async with ses.get(f"{base}/state", timeout=req_timeout) as r:
                        state = await r.json()
                except (aiohttp.ClientError, TimeoutError, ValueError):
                    await asyncio.sleep(interval)
                    continue
                if isinstance(state, dict) and not state.get("locked"):
                    yield StepMsg(text="已解锁（按 /state 判定）")
                    return
                await asyncio.sleep(interval)

            raise BwxrkStepError(f"解锁后仍处于锁定状态（{timeout:.0f} 秒）")

    # ------------------------------------------------------------------
    # 步骤三：SSH 拉起游戏进程
    # ------------------------------------------------------------------
    async def start_game(
        self, timeout: float = 60.0
    ) -> AsyncGenerator[StepMsg, None]:
        cfg = self.config
        yield StepMsg(text="正在通过 SSH 启动游戏")

        try:
            async with asyncssh.connect(
                cfg.ip,
                port=cfg.ssh_port,
                username=cfg.ssh_user,
                password=cfg.ssh_pwd,
                known_hosts=None,
            ) as conn:
                proc = await conn.create_process(cfg.launch_cmd, encoding=None)
                try:
                    await asyncio.wait_for(proc.stdout.read(1024), timeout=timeout)
                except TimeoutError:
                    # 远端命令没有输出是常态，等满 timeout 也算启动成功
                    pass
        except BwxrkStepError:
            raise
        except Exception as e:
            raise BwxrkStepError(f"SSH 启动失败：{type(e).__name__}") from e

        yield StepMsg(text="游戏进程已启动")

    # ------------------------------------------------------------------
    # 步骤四：按张数与间隔截图
    # ------------------------------------------------------------------
    async def capture(
        self, count: int = 2, interval: int = 30
    ) -> AsyncGenerator[StepMsg, None]:
        cfg = self.config
        count = self.clamp_shots(count)
        interval = self.clamp_interval(interval)

        yield StepMsg(text=f"开始截图：{count} 张，间隔 {interval} 秒")
        for i in range(1, count + 1):
            try:
                path = await download_image_by_url(
                    f"http://{cfg.ip}:{cfg.port}/screen"
                )
                yield StepMsg(image=path)
            except Exception as e:
                logger.warning(f"保卫向日葵 截图失败：{type(e).__name__}")
                yield StepMsg(text=f"第 {i}/{count} 张截图失败：{type(e).__name__}")
            if i < count:
                await asyncio.sleep(interval)

    # ------------------------------------------------------------------
    # 全流程：唤醒 → 解锁 → 启动 → 截图
    # ------------------------------------------------------------------
    async def run(
        self, count: int = 2, interval: int = 30
    ) -> AsyncGenerator[StepMsg, None]:
        async for msg in self.wake():
            yield msg
        async for msg in self.unlock():
            yield msg
        async for msg in self.start_game():
            yield msg
        async for msg in self.capture(count, interval):
            yield msg
