"""Вход в сервисы через окно установленного браузера (Playwright). Общее для eLearn, ЛК и MAX.

Пользователь сам входит на странице сервиса (пароль, SSO, код из SMS), программа поля ввода
не читает: только ждёт признака, что вход завершён, и забирает то, что нужно (куки, токен).
Браузер берётся установленный (Chrome, затем Edge), ничего не скачивается.
"""

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
import sys
from typing import Any


class LoginError(Exception):
    pass


def _bring_windows_to_front(profile_dir: Path | None = None) -> None:
    """На Windows принудительно показывает окно Chrome/Edge (даже если сервер запущен из фонового процесса)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        user32 = ctypes.windll.user32
        SW_RESTORE = 9

        # Показываем окна Chrome/Edge, созданные недавно (если процесс унаследовал SW_HIDE)
        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def cb(hwnd, _):
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if cls.value == "Chrome_WidgetWin_1":
                title = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                if title.value and ("urfu" in title.value.lower() or "vk" in title.value.lower()
                                    or "вход" in title.value.lower() or "keycloak" in title.value.lower()
                                    or "google chrome" in title.value.lower() or "about:blank" in title.value.lower()):
                    user32.ShowWindow(hwnd, SW_RESTORE)
                    user32.SetForegroundWindow(hwnd)
            return True

        user32.EnumWindows(cb, 0)
    except Exception:
        pass


async def launch(p, channel: str = "auto", headless: bool = False, user_data_dir: Path | None = None):
    """(browser или None, context). С user_data_dir профиль постоянный: сессия переживает перезапуск."""
    from playwright.async_api import Error as PlaywrightError

    args = [] if headless else ["--window-position=120,80", "--window-size=1100,820"]
    for candidate in ("chrome", "msedge") if channel == "auto" else (channel,):
        try:
            if user_data_dir is not None:
                user_data_dir.mkdir(parents=True, exist_ok=True)
                context = await p.chromium.launch_persistent_context(
                    str(user_data_dir), channel=candidate, headless=headless, args=args,
                )
                return None, context
            browser = await p.chromium.launch(channel=candidate, headless=headless, args=args)
            return browser, await browser.new_context()
        except PlaywrightError:
            continue
    raise LoginError("Не найден установленный Chrome или Edge")


async def wait_for_login(
    start_url: str,
    logged_in: Callable[[Any], Awaitable[bool]],
    channel: str = "auto",
    timeout: float = 600,
    poll: float = 2.0,
    user_data_dir: Path | None = None,
) -> list[dict]:
    """Открывает окно на start_url и ждёт, пока logged_in(page) не станет True. Возвращает куки.

    Профиль временный (если не задан user_data_dir): после закрытия окна в нём ничего не остаётся.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context = await launch(p, channel, headless=False, user_data_dir=user_data_dir)
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.bring_to_front()
            _bring_windows_to_front(user_data_dir)
            try:
                await page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
            except Exception:
                # Сайт может долго редиректить (например, SSO или VPN): оставляем окно открытым пользователю
                pass
            _bring_windows_to_front(user_data_dir)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            while True:
                if page.is_closed():
                    raise LoginError("Окно входа закрыто до завершения входа")
                try:
                    if await logged_in(page):
                        return await context.cookies()
                except Exception:
                    pass  # страница в процессе перехода: проверим в следующий раз
                if loop.time() > deadline:
                    raise LoginError("Вход не завершён за отведённое время")
                await asyncio.sleep(poll)
        finally:
            await (browser.close() if browser else context.close())


async def wait_until_closed(start_url: str, user_data_dir: Path, channel: str = "auto", timeout: float = 900) -> None:
    """Открывает окно с постоянным профилем и ждёт, пока пользователь сам его закроет.

    Для сервисов, где признак входа надёжно не определить (MAX): вошли — закрыли окно.
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        _, context = await launch(p, channel, headless=False, user_data_dir=user_data_dir)
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(start_url)
        closed = asyncio.get_running_loop().create_future()
        context.on("close", lambda *_: closed.done() or closed.set_result(None))
        page.on("close", lambda *_: closed.done() or closed.set_result(None))
        try:
            await asyncio.wait_for(closed, timeout)
        except TimeoutError as exc:
            raise LoginError("Окно не закрыто за отведённое время") from exc
        finally:
            try:
                await context.close()
            except Exception:
                pass
