import { expect, it } from "vitest";
import type { EditDocument } from "./document";
import { titleCardLayout } from "./render";

/** Letters 0.6 of the font size wide, on a font whose line is as tall as its size. */
function context() {
  let px = 10;
  return {
    set font(value: string) { px = Number.parseFloat(value); },
    get font() { return `${px}px x`; },
    measureText: (text: string) => ({ width: text.length * px * 0.6, fontBoundingBoxAscent: px * 0.8, fontBoundingBoxDescent: px * 0.2 }),
  } as unknown as CanvasRenderingContext2D;
}
const doc = (hookTitle: string) =>
  ({ hookTitle, captions: { font: "Montserrat-Black", uppercase: true, template: "punch" }, textTransforms: {} }) as unknown as EditDocument;

it("keeps the title card inside the frame, on balanced lines", () => {
  const short = titleCardLayout(context(), doc("GTA 6"), 1080, 1920);
  expect(short.lines).toEqual(["GTA 6"]);
  expect(short.x).toBe(540);
  const long = titleCardLayout(context(), doc("this extraordinarily long headline never reaches its point"), 1080, 1920);
  expect(long.lines.length).toBeLessThanOrEqual(3);
  expect(long.width).toBeLessThanOrEqual(1080 * 0.86 + 1);
  expect(long.lines.join(" ")).toBe("THIS EXTRAORDINARILY LONG HEADLINE NEVER REACHES ITS POINT");
});
