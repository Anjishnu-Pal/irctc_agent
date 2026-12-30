from __future__ import annotations

import asyncio
import math
import random
from patchright.async_api import Locator, Page


class HumanInput:
    """Smooth pointer movement, wheel scrolling, and variable-cadence typing."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.x: float = random.uniform(280.0, 460.0)
        self.y: float = random.uniform(200.0, 340.0)

    async def _scroll_into_view_smooth(self, locator: Locator) -> None:
        viewport_h = await self.page.evaluate("window.innerHeight")
        for _ in range(18):
            box = await locator.bounding_box()
            if not box:
                await locator.scroll_into_view_if_needed()
                return
            center_y = box["y"] + box["height"] / 2
            if 90 <= center_y <= viewport_h - 90:
                return
            direction = 1 if center_y > viewport_h - 90 else -1
            step = direction * random.uniform(140.0, 260.0)
            await self.page.mouse.wheel(0, step)
            await asyncio.sleep(random.uniform(0.045, 0.095))
        await locator.scroll_into_view_if_needed()

    async def move_to(self, target_x: float, target_y: float) -> None:
        x0, y0 = self.x, self.y
        dist = math.hypot(target_x - x0, target_y - y0)
        steps = max(10, min(24, int(dist / 35) + random.randint(6, 10)))

        # Randomized cubic Bezier control points
        spread = min(140.0, max(25.0, dist * 0.25))
        cx1 = x0 + (target_x - x0) * random.uniform(0.25, 0.45) + random.uniform(-spread, spread)
        cy1 = y0 + (target_y - y0) * random.uniform(0.25, 0.45) + random.uniform(-spread, spread)
        cx2 = x0 + (target_x - x0) * random.uniform(0.55, 0.80) + random.uniform(-spread, spread)
        cy2 = y0 + (target_y - y0) * random.uniform(0.55, 0.80) + random.uniform(-spread, spread)

        for i in range(1, steps + 1):
            # Ease-in-out timing curve
            u = i / steps
            t = u * u * (3 - 2 * u)
            mt = 1 - t

            px = (mt**3) * x0 + 3 * (mt**2) * t * cx1 + 3 * mt * (t**2) * cx2 + (t**3) * target_x
            py = (mt**3) * y0 + 3 * (mt**2) * t * cy1 + 3 * mt * (t**2) * cy2 + (t**3) * target_y

            if i < steps:
                px += random.uniform(-1.5, 1.5)
                py += random.uniform(-1.5, 1.5)

            await self.page.mouse.move(px, py)
            await asyncio.sleep(random.uniform(0.008, 0.022))

        self.x, self.y = target_x, target_y

    async def click(self, locator: Locator, pause_after: tuple[float, float] = (0.08, 0.18)) -> None:
        await locator.wait_for(state="visible", timeout=5000)
        await self._scroll_into_view_smooth(locator)

        box = await locator.bounding_box()
        if not box or box["width"] <= 0 or box["height"] <= 0:
            await locator.click()
            return

        tx = box["x"] + box["width"] * random.uniform(0.25, 0.75)
        ty = box["y"] + box["height"] * random.uniform(0.25, 0.75)

        await self.move_to(tx, ty)
        await asyncio.sleep(random.uniform(0.04, 0.10))
        await self.page.mouse.down()
        await asyncio.sleep(random.uniform(0.045, 0.095))
        await self.page.mouse.up()
        await asyncio.sleep(random.uniform(*pause_after))

    async def type_text(self, locator: Locator, text: str, clear_first: bool = True) -> None:
        await self.click(locator, pause_after=(0.05, 0.12))
        if clear_first:
            await self.page.keyboard.press("Control+A")
            await asyncio.sleep(random.uniform(0.03, 0.07))
            await self.page.keyboard.press("Backspace")
            await asyncio.sleep(random.uniform(0.05, 0.12))

        for ch in text:
            await self.page.keyboard.type(ch)
            await asyncio.sleep(random.uniform(0.045, 0.135))

    async def dwell(self, min_sec: float = 6.0, max_sec: float = 8.0) -> None:
        """Pause with subtle scroll/pointer activity before form submission."""
        remaining = random.uniform(min_sec, max_sec)
        end_at = asyncio.get_running_loop().time() + remaining
        while asyncio.get_running_loop().time() < end_at:
            dx = random.uniform(-45.0, 45.0)
            dy = random.uniform(-25.0, 25.0)
            await self.move_to(max(50.0, self.x + dx), max(50.0, self.y + dy))
            await asyncio.sleep(random.uniform(0.6, 1.3))