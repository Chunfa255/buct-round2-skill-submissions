"""Build a review-only PNG from exported PNGs; no model or internet needed."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

from PIL import Image, ImageDraw


def read_png(path):
    blob = Path(path).read_bytes()
    with Image.open(BytesIO(blob)) as img:
        if img.format != "PNG" or img.width * img.height > 30_000_000:
            raise ValueError("needs a PNG of at most 30 million pixels")
        if getattr(img, "n_frames", 1) != 1:
            raise ValueError("animated PNG is not a static review input")
        return img.convert("RGBA"), sha256(blob).hexdigest()


def make_sheet(rows, cell):
    w, h = cell
    title_h = 50
    canvas = Image.new("RGB", (3*w, len(rows)*(h+title_h)), "#f4f6f8")
    draw = ImageDraw.Draw(canvas)
    evidence = []
    for idx, (label, *paths) in enumerate(rows):
        if paths[-1] == "-":
            raise ValueError("a real candidate PNG is required for each row")
        inputs = [read_png(p) if p != "-" else (None, None) for p in paths]
        # Common scale ensures e.g. a 128 px icon is visibly larger than a
        # 96 px icon in the same row. Do not magnify small art by default.
        scale = min([1.] + [min((w-16)/im.width, (h-16)/im.height)
                            for im, _ in inputs if im is not None])
        y0 = idx*(h+title_h)
        row = dict(label=label, scale=scale, panels={})
        for col, (role, path, (im, digest)) in enumerate(zip(
                ("original", "reference", "candidate"), paths, inputs)):
            x0 = col*w
            draw.text((x0+8, y0+8), f"Row {idx+1} / {role}", fill="#13293d")
            if im is None:
                draw.text((x0+8, y0+27), "Not supplied", fill="#506375")
                continue
            thumb = (max(1,round(im.width*scale)), max(1,round(im.height*scale)))
            draw.text((x0+8, y0+27), f"{im.width} x {im.height} px", fill="#506375")
            x = x0+(w-thumb[0])//2
            y = y0+title_h+(h-thumb[1])//2
            panel = Image.new("RGB",thumb,"#ffffff")
            checker = ImageDraw.Draw(panel)
            for yy in range(0,thumb[1],12):
                for xx in range(0,thumb[0],12):
                    if (xx//12+yy//12)%2:
                        checker.rectangle((xx,yy,min(xx+11,thumb[0]-1),min(yy+11,thumb[1]-1)),fill="#d8e1e8")
            if thumb != im.size:
                im = im.resize(thumb,Image.Resampling.LANCZOS if hasattr(Image,"Resampling") else Image.LANCZOS)
            panel.paste(im,(0,0),im.getchannel("A"))
            canvas.paste(panel,(x,y))
            row["panels"][role] = dict(file=Path(path).name, sha256=digest,
                                          display_box=[x,y,*thumb])
        evidence.append(row)
    return canvas,evidence


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("output",type=Path)
    ap.add_argument("--row", nargs=4, action="append", required=True,
                    metavar=("LABEL","ORIGINAL_OR_DASH","REFERENCE_OR_DASH","CANDIDATE"))
    ap.add_argument("--cell",nargs=2,type=int,default=(640,420),metavar=("WIDTH","HEIGHT"))
    args = ap.parse_args()
    if (not 1<=len(args.row)<=8 or args.output.suffix.lower() != ".png" or
            not all(96<=n<=900 for n in args.cell)):
        ap.error("use 1 to 8 rows, PNG output, and cell dimensions 96 to 900")
    try:
        sheet,evidence = make_sheet(args.row,args.cell)
        buffer = BytesIO()
        sheet.save(buffer,format="PNG")
        with args.output.open("xb") as handle:
            handle.write(buffer.getvalue())
    except (ValueError,OSError,Image.DecompressionBombError) as exc:
        ap.exit(1,f"preview sheet not written: {exc}\n")
    print(json.dumps(dict(review_only=True, output=args.output.name, rows=evidence),
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
