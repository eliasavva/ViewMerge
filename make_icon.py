"""Generate viewmerge.ico (Windows) + viewmerge.png (source for the macOS .icns).

Four colored view-tiles on a dark rounded card."""
from PIL import Image, ImageDraw

S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)

# dark rounded background card
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=48, fill=(22, 27, 45, 255))
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=48, outline=(70, 82, 120, 255), width=4)

# 2x2 grid of "view" tiles in distinct colors
tiles = [
    ((40, 40), (118, 118), (46, 204, 190)),    # teal
    ((138, 40), (216, 118), (240, 128, 92)),   # coral
    ((40, 138), (118, 216), (245, 197, 66)),   # gold
    ((138, 138), (216, 216), (126, 214, 123)), # green
]
for (x0, y0), (x1, y1), color in tiles:
    d.rounded_rectangle([x0, y0, x1, y1], radius=16, fill=color + (255,))

# a small ping-pong arrow across the middle to hint at the flip-book motion
d.line([(60, 128), (196, 128)], fill=(255, 255, 255, 235), width=8)
d.polygon([(196, 116), (220, 128), (196, 140)], fill=(255, 255, 255, 235))
d.polygon([(60, 116), (36, 128), (60, 140)], fill=(255, 255, 255, 235))

img.save("viewmerge.ico",
         sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote viewmerge.ico")

# 1024px PNG - build_mac.sh turns this into viewmerge.icns for the Mac build
img.resize((1024, 1024), Image.LANCZOS).save("viewmerge.png")
print("wrote viewmerge.png")