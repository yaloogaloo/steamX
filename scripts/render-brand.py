"""Render the original steamX vectors and their pixel-adjusted Windows sizes."""

import argparse
from io import BytesIO
import os
from pathlib import Path
import struct

from PIL import Image, ImageDraw, ImageFont
from PySide6.QtCore import QRectF
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer


DESIGNS = {
    'A-cut': (
        '<rect x="3" y="3" width="42" height="42" rx="9" fill="#132A36"/>',
        '<path fill="#4BE4BB" d="M11 15l5-4 20 21-5 5z"/>'
        '<path fill="#E4FFF5" d="M15 37l-4-5 21-21 5 5z"/>',
        '<rect x="2" y="2" width="44" height="44" rx="9" fill="#132A36"/>',
        '<path fill="#4BE4BB" d="M10 15l6-5 22 23-6 5z"/>'
        '<path fill="#E4FFF5" d="M15 38l-5-6 23-22 5 6z"/>',
    ),
    'B-jaws': (
        '<circle cx="24" cy="24" r="21" fill="#163842"/>',
        '<path fill="#70F2CD" d="M10 12h9l11 12-11 12h-9l11-12z"/>'
        '<path fill="#ECFFF9" d="M29 12h9L27 24l11 12h-9L18 24z"/>',
        '<circle cx="24" cy="24" r="22.5" fill="#163842"/>',
        '<path fill="#70F2CD" d="M8 12h10l11 12-11 12H8l11-12z"/>'
        '<path fill="#ECFFF9" d="M30 12h10L29 24l11 12H30L19 24z"/>',
    ),
    'C-orbit': (
        '<polygon fill="#152B45" points="10,5 37,5 43,11 43,36 35,43 11,43 5,37 5,12"/>',
        '<polygon fill="#91F2DB" points="12,13 20,13 24,18 28,13 36,13 28,23 36,35 28,35 24,29 20,35 12,35 20,23"/>',
        '<polygon fill="#152B45" points="9,4 38,4 45,11 45,37 37,44 10,44 4,38 4,11"/>',
        '<polygon fill="#91F2DB" points="10,12 19,12 24,18 29,12 38,12 29,23 38,36 29,36 24,29 19,36 10,36 19,23"/>',
    ),
}
SIZES = (16, 24, 32, 48, 64, 128, 256)


def svg(parts):
    return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" width="48" height="48">\n  ' + '\n  '.join(parts) + '\n</svg>\n'


def render(source, size):
    renderer = QSvgRenderer(source.encode('utf-8'))
    if not renderer.isValid():
        raise ValueError('Invalid brand vector')
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(painter, QRectF(0, 0, size, size))
    painter.end()
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    return Image.frombytes('RGBA', (size, size), bytes(image.constBits()))


def ico(path, frames):
    directory, payloads = bytearray(), []
    offset = 6 + 16 * len(frames)
    for size, frame in frames.items():
        stream = BytesIO()
        frame.save(stream, format='ICO', sizes=[(size, size)], bitmap_format='bmp' if size < 256 else 'png')
        payload = stream.getvalue()[22:]
        directory.extend(struct.pack('<BBBBHHII', size % 256, size % 256, 0, 0, 1, 32, len(payload), offset))
        payloads.append(payload)
        offset += len(payload)
    path.write_bytes(struct.pack('<HHH', 0, 1, len(frames)) + bytes(directory) + b''.join(payloads))


def native_references(size):
    import ctypes
    from ctypes import wintypes

    extract = ctypes.WinDLL('user32').PrivateExtractIconsW
    extract.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                        ctypes.POINTER(wintypes.HICON), ctypes.POINTER(wintypes.UINT), wintypes.UINT, wintypes.UINT)
    extract.restype = wintypes.UINT
    destroy = ctypes.WinDLL('user32').DestroyIcon
    destroy.argtypes = (wintypes.HICON,)
    windows = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'System32'
    for label, location in (('Command Prompt', 'cmd.exe'), ('PowerShell', 'WindowsPowerShell/v1.0/powershell.exe'),
                            ('Remote Desktop', 'mstsc.exe')):
        handle = wintypes.HICON()
        if extract(str(windows / location), 0, size, size, ctypes.byref(handle), None, 1, 0) == 1 and handle:
            try:
                image = QImage.fromHICON(handle.value).convertToFormat(QImage.Format.Format_RGBA8888)
                if not image.isNull():
                    yield label, Image.frombytes('RGBA', (image.width(), image.height()), bytes(image.constBits()))
            finally:
                destroy(handle)


def compare(out, frames):
    font_path = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts/segoeui.ttf'
    font = ImageFont.truetype(str(font_path), 15)
    for theme, bg, fg in (('light', '#EDF1F5', '#16242D'), ('dark', '#20252B', '#EEF3F6')):
        sheet = Image.new('RGBA', (880, 320), bg)
        draw = ImageDraw.Draw(sheet)
        draw.text((18, 12), f'steamX  |  {theme.title()} taskbar  |  actual pixels', fill=fg, font=font)
        for index, size in enumerate(SIZES[:4]):
            y = 49 + index * 64
            draw.text((18, y + 17), f'{size} px', fill=fg, font=font)
            for col, name in enumerate(DESIGNS):
                x = 136 + col * 115
                if not index:
                    draw.text((x - 10, y - 11), name, fill=fg, font=font)
                sheet.alpha_composite(frames[name][size], (x - size // 2, y + (48 - size) // 2))
            for col, (name, icon) in enumerate(native_references(size)):
                x = 505 + col * 133
                if not index:
                    draw.text((x - 28, y - 11), name, fill=fg, font=font)
                sheet.alpha_composite(icon, (x - size // 2, y + (48 - size) // 2))
        sheet.save(out / f'taskbar-{theme}.png')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('output', type=Path)
    parser.add_argument('--install', type=Path)
    args = parser.parse_args()
    app = QGuiApplication([])
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    frames = {}
    for name, parts in DESIGNS.items():
        source, compact = svg(parts[:2]), svg(parts[2:])
        (out / f'{name}.svg').write_text(source, encoding='utf-8', newline='\n')
        (out / f'{name}-small.svg').write_text(compact, encoding='utf-8', newline='\n')
        render(source, 1024).save(out / f'{name}-1024.png')
        frames[name] = {size: render(compact if size <= 24 else source, size) for size in SIZES}
        for size in SIZES[:4]:
            frames[name][size].save(out / f'{name}-{size}.png')
    compare(out, frames)
    if args.install:
        args.install.mkdir(parents=True, exist_ok=True)
        for source, target in (('A-cut.svg', 'steamX.svg'), ('A-cut-small.svg', 'steamX-small.svg'),
                               ('A-cut-1024.png', 'steamX.png')):
            (args.install / target).write_bytes((out / source).read_bytes())
        ico(args.install / 'steamX.ico', frames['A-cut'])


if __name__ == '__main__':
    main()
