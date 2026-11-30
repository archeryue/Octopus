/** The rendered box of an attachment thumbnail (chat-scroll.md §5.1).
 *
 * Given the image's recorded dimensions, its size inside the thumbnail limits
 * — fixed before the image has loaded, so the message does not grow when it
 * arrives. Without dimensions (a non-image, an older or unreadable one) the
 * box is fixed instead and the image is contained in it.
 */
export const THUMB_MAX_W = 256; // 16rem
export const THUMB_MAX_H = 160;
/** The smallest frame a thumbnail sits in. An icon-sized image is drawn at its
 * own size, never blown up, but its frame is at least this — a 2×2 px target
 * cannot be clicked, and its download button would be clipped away. */
export const THUMB_MIN_FRAME = 48;

export function thumbnailBox(
  width: number | null | undefined,
  height: number | null | undefined
): { width: number; height: number } {
  if (!width || !height || width <= 0 || height <= 0) {
    return { width: THUMB_MAX_W, height: THUMB_MAX_H };
  }
  const scale = Math.min(1, THUMB_MAX_W / width, THUMB_MAX_H / height);
  return {
    width: Math.max(1, Math.round(width * scale)),
    height: Math.max(1, Math.round(height * scale)),
  };
}

/** The frame a markdown image renders in: its size is unknown until it loads,
 * so the frame is fixed and the image contained in it (§5.2). */
export const MARKDOWN_IMAGE_HEIGHT = 240;
