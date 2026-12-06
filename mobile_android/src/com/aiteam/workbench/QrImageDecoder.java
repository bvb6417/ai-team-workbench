package com.aiteam.workbench;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.LuminanceSource;
import com.google.zxing.MultiFormatReader;
import com.google.zxing.RGBLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.GlobalHistogramBinarizer;
import com.google.zxing.common.HybridBinarizer;

import java.io.InputStream;
import java.util.Collections;
import java.util.EnumMap;
import java.util.Map;

/**
 * Multi-pass offline ZXing QR decoder for local gallery images and remote-desktop screenshots.
 */
public final class QrImageDecoder {
    private QrImageDecoder() {}

    public static String decodeFromUri(Context ctx, Uri uri) {
        if (ctx == null || uri == null) return "";
        try {
            BitmapFactory.Options bounds = new BitmapFactory.Options();
            bounds.inJustDecodeBounds = true;
            try (InputStream is = ctx.getContentResolver().openInputStream(uri)) {
                if (is == null) return "";
                BitmapFactory.decodeStream(is, null, bounds);
            }
            int origW = bounds.outWidth;
            int origH = bounds.outHeight;
            if (origW <= 0 || origH <= 0) return "";

            int maxDim = Math.max(origW, origH);
            int sample = 1;
            while (maxDim / (sample * 2) >= 1600) {
                sample *= 2;
            }

            // Pass 1: high-detail decode (~1600-3200px)
            Bitmap bmp = decodeSampled(ctx, uri, sample);
            if (bmp != null) {
                try {
                    String hit = decodeBitmapMultiPass(bmp);
                    if (!hit.isEmpty()) return hit;

                    // Pass 2: smooth out remote-desktop compression artifacts via ~960px downscale
                    int bw = bmp.getWidth();
                    int bh = bmp.getHeight();
                    int bMax = Math.max(bw, bh);
                    if (bMax > 1050) {
                        float scale = 960f / bMax;
                        int sw = Math.max(1, Math.round(bw * scale));
                        int sh = Math.max(1, Math.round(bh * scale));
                        Bitmap small = Bitmap.createScaledBitmap(bmp, sw, sh, true);
                        try {
                            hit = decodeBitmapMultiPass(small);
                            if (!hit.isEmpty()) return hit;
                        } finally {
                            if (small != bmp) small.recycle();
                        }
                    }
                } finally {
                    bmp.recycle();
                }
            }

            // Pass 3: full original resolution if Pass 1 was downsampled (helps tiny QR in huge screenshots)
            if (sample > 1 && (long) origW * origH <= 18_000_000L) {
                Bitmap full = decodeSampled(ctx, uri, 1);
                if (full != null) {
                    try {
                        return decodeBitmapMultiPass(full);
                    } finally {
                        full.recycle();
                    }
                }
            }
        } catch (Throwable ignored) {
        }
        return "";
    }

    private static Bitmap decodeSampled(Context ctx, Uri uri, int sampleSize) {
        try (InputStream is = ctx.getContentResolver().openInputStream(uri)) {
            if (is == null) return null;
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inSampleSize = Math.max(1, sampleSize);
            opts.inPreferredConfig = Bitmap.Config.ARGB_8888;
            return BitmapFactory.decodeStream(is, null, opts);
        } catch (Throwable e) {
            return null;
        }
    }

    private static String decodeBitmapMultiPass(Bitmap bmp) {
        int w = bmp.getWidth();
        int h = bmp.getHeight();
        if (w <= 0 || h <= 0) return "";
        int[] pixels = new int[w * h];
        bmp.getPixels(pixels, 0, w, 0, 0, w, h);

        Map<DecodeHintType, Object> hints = new EnumMap<>(DecodeHintType.class);
        hints.put(DecodeHintType.POSSIBLE_FORMATS, Collections.singletonList(BarcodeFormat.QR_CODE));
        hints.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
        hints.put(DecodeHintType.CHARACTER_SET, "UTF-8");

        MultiFormatReader reader = new MultiFormatReader();
        reader.setHints(hints);

        LuminanceSource src = new RGBLuminanceSource(w, h, pixels);
        String hit = tryDecode(reader, new BinaryBitmap(new HybridBinarizer(src)));
        if (!hit.isEmpty()) return hit;

        hit = tryDecode(reader, new BinaryBitmap(new GlobalHistogramBinarizer(src)));
        if (!hit.isEmpty()) return hit;

        LuminanceSource inv = src.invert();
        hit = tryDecode(reader, new BinaryBitmap(new HybridBinarizer(inv)));
        if (!hit.isEmpty()) return hit;

        return tryDecode(reader, new BinaryBitmap(new GlobalHistogramBinarizer(inv)));
    }

    private static String tryDecode(MultiFormatReader reader, BinaryBitmap bitmap) {
        try {
            Result res = reader.decodeWithState(bitmap);
            if (res != null && res.getText() != null) {
                return res.getText().trim();
            }
        } catch (Exception ignored) {
        } finally {
            reader.reset();
        }
        return "";
    }
}
