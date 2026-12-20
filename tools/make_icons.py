"""Draw the app icon (black field, white frame, rising curve) as PNGs without PIL."""
import math, struct, sys, zlib

def png(path, n):
    pad = n * 0.17; lw = n * 0.055
    x0, y0, x1, y1 = pad, pad, n - pad, n - pad
    # curve: hockey stick from bottom-left to top-right inside the frame
    pts = [(x0 + (x1 - x0) * t, y1 - (y1 - y0) * (t ** 4)) for t in [i / 400 for i in range(401)]]
    rows = []
    for y in range(n):
        row = bytearray([0])
        for x in range(n):
            fx, fy = x + .5, y + .5
            d_frame = min(abs(fx - x0) if y0 - lw / 2 <= fy <= y1 + lw / 2 else 1e9, abs(fx - x1) if y0 - lw / 2 <= fy <= y1 + lw / 2 else 1e9,
                          abs(fy - y0) if x0 - lw / 2 <= fx <= x1 + lw / 2 else 1e9, abs(fy - y1) if x0 - lw / 2 <= fx <= x1 + lw / 2 else 1e9)
            on = d_frame <= lw / 2
            if not on and x0 <= fx <= x1 and y0 <= fy <= y1:
                # under the curve filled white (like the Singularity-style mark)
                t = (fx - x0) / (x1 - x0)
                on = fy >= y1 - (y1 - y0) * t ** 4
            v = 255 if on else 0
            row += bytes([v, v, v])
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    open(path, "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 2, 0, 0, 0))
                           + chunk(b"IDAT", raw) + chunk(b"IEND", b""))

out = sys.argv[1]
for n, name in [(512, "icon-512.png"), (192, "icon-192.png"), (180, "apple-touch-icon.png")]:
    png(f"{out}/{name}", n)
