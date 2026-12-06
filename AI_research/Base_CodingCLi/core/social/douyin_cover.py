"""Set the profile cover in Douyin's current, separate portrait editor."""
from __future__ import annotations

from core.douyin import DouyinError


async def set_portrait_cover(page, path: str, native_click, *, landscape_path: str = '') -> None:
    """Use the labelled 3:4 tile, then read back its saved portrait thumbnail."""
    stage = '查找竖封面入口'
    try:
        tile = page.locator('[class*="coverControl-"]').filter(has=page.get_by_text('竖封面3:4', exact=True))
        if await tile.count() != 1:
            raise DouyinError('未找到唯一的抖音竖封面入口，请检查上传页面。')
        previous = await tile.locator('img').first.get_attribute('src')
        stage = '打开封面编辑窗口'
        await native_click(page, tile.locator('[class^="cover-"]').first)
        modal = page.locator('div.dy-creator-content-modal').first
        await modal.wait_for(state='visible', timeout=15000)
        stage = '切换竖封面标签'
        portrait_tab = modal.get_by_text('设置竖封面', exact=True)
        if await portrait_tab.count():
            await native_click(page, portrait_tab.first)
        # The other file input is an AI reference slot, not the actual cover upload.
        stage = '查找竖封面上传控件'
        upload = modal.locator('.semi-upload:has(.semi-upload-drag-area-main-text) input.semi-upload-hidden-input').first
        if not await upload.count():
            raise DouyinError('抖音封面上传位置已变化，请检查竖封面编辑窗口。')
        stage = '上传竖封面文件'
        await upload.set_input_files(path)
        stage = '等待竖封面预览加载'
        await page.wait_for_function('''() => Array.from(document.querySelectorAll(
            'div.dy-creator-content-modal img')).some(im => im.naturalWidth > 300 && im.naturalHeight > im.naturalWidth)''', timeout=45000)
        if landscape_path:
            stage = '上传横封面文件'
            await native_click(page, modal.get_by_text('设置横封面', exact=True).first)
            await modal.locator('.semi-upload:has(.semi-upload-drag-area-main-text) input.semi-upload-hidden-input').first.set_input_files(landscape_path)
            stage = '等待横封面预览加载'
            await page.wait_for_function('''() => Array.from(document.querySelectorAll(
                'div.dy-creator-content-modal img')).some(im => im.naturalWidth > 300 &&
                Math.abs(im.naturalWidth / im.naturalHeight - 4 / 3) < 0.02)''', timeout=45000)
        stage = '等待完成按钮可点击'
        done = modal.get_by_role('button', name='完成', exact=True).first
        await done.wait_for(state='visible', timeout=10000)
        await page.wait_for_function('''() => Array.from(document.querySelectorAll(
            'div.dy-creator-content-modal button')).some(b => b.textContent.trim() === '完成' &&
            !b.disabled && !b.className.includes('semi-button-disabled'))''', timeout=45000)
        stage = '点击完成保存封面'
        await native_click(page, done)
        # Douyin recommends adding a horizontal cover when only the portrait was supplied.
        stage = '等待封面编辑窗口关闭'
        try:
            await modal.wait_for(state='hidden', timeout=3000)
        except Exception:
            skip = page.get_by_role('button', name='暂不设置', exact=True)
            if await skip.count() == 1:
                await native_click(page, skip)
        await modal.wait_for(state='hidden', timeout=15000)
        stage = '回读已保存竖封面缩略图'
        await page.wait_for_function('''previous => {
            const tile = Array.from(document.querySelectorAll('[class*="coverControl-"]'))
                .find(el => el.textContent.includes('竖封面3:4'));
            const image = tile?.querySelector('img');
            return image && image.getAttribute('src') !== previous && image.naturalWidth > 0 &&
                image.naturalHeight > image.naturalWidth;
        }''', arg=previous, timeout=30000)
    except DouyinError:
        raise
    except Exception as exc:
        detail = f'：{str(exc).splitlines()[0][:120]}' if str(exc).strip() else ''
        raise DouyinError(
            f'抖音竖封面未能完成设置或保存（步骤：{stage}，{type(exc).__name__}{detail}），已停止在发布前；请检查封面编辑窗口。'
        ) from None
