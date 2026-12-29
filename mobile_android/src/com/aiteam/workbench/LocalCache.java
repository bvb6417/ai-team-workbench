package com.aiteam.workbench;

import android.content.Context;
import android.util.Base64;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Comparator;
import java.util.Locale;

/**
 * Persistent on-device disk cache for conversation messages, bootstrap metadata,
 * and chat images (binary files with automatic LRU eviction).
 * Enables instant WeChat-like cold starts without re-downloading messages or images.
 */
public final class LocalCache {
    public static final String IMG_URL_PREFIX = "file:///android_asset/ui/__imgcache__/";
    private static final long MAX_IMG_CACHE_BYTES = 120L * 1024L * 1024L; // 120 MB LRU
    private static final long MAX_JSON_CACHE_BYTES = 20L * 1024L * 1024L; // 20 MB LRU
    private static final String[] IMG_EXTS = {"png", "jpg", "jpeg", "webp", "gif", "bmp"};

    private final File rootDir;
    private final File jsonDir;
    private final File imgDir;

    public LocalCache(Context ctx) {
        this.rootDir = new File(ctx.getFilesDir(), "local_cache_v1");
        this.jsonDir = new File(rootDir, "json");
        this.imgDir = new File(rootDir, "images");
        ensureDirs();
    }

    private void ensureDirs() {
        if (!jsonDir.exists()) jsonDir.mkdirs();
        if (!imgDir.exists()) imgDir.mkdirs();
    }

    public File getImagesDir() {
        ensureDirs();
        return imgDir;
    }

    private File jsonFileForKey(String key) {
        ensureDirs();
        String safe = key == null ? "" : key.trim();
        if ("bootstrap".equals(safe) || "active_conv".equals(safe)) {
            return new File(jsonDir, safe + ".json");
        }
        String hash = DeviceIdentity.sha256Hex(safe.getBytes(StandardCharsets.UTF_8));
        return new File(jsonDir, "k_" + hash + ".json");
    }

    public String readText(String key) {
        if (key == null || key.trim().isEmpty()) return "";
        File f = jsonFileForKey(key);
        if (!f.isFile() || f.length() <= 0) return "";
        touchIfStale(f);
        try (FileInputStream fis = new FileInputStream(f)) {
            ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(f.length(), 262144));
            byte[] buf = new byte[16384];
            int n;
            while ((n = fis.read(buf)) != -1) {
                bos.write(buf, 0, n);
            }
            return new String(bos.toByteArray(), StandardCharsets.UTF_8);
        } catch (Exception ignored) {
            return "";
        }
    }

    public void writeText(String key, String content) {
        if (key == null || key.trim().isEmpty() || content == null) return;
        File target = jsonFileForKey(key);
        File tmp = new File(jsonDir, target.getName() + ".tmp." + Thread.currentThread().getId());
        try {
            byte[] data = content.getBytes(StandardCharsets.UTF_8);
            try (FileOutputStream fos = new FileOutputStream(tmp)) {
                fos.write(data);
                fos.flush();
            }
            if (!tmp.renameTo(target)) {
                // Fallback direct overwrite on filesystems that disallow rename over existing
                try (FileOutputStream fos = new FileOutputStream(target)) {
                    fos.write(data);
                    fos.flush();
                }
                tmp.delete();
            }
            evictIfNeeded(jsonDir, MAX_JSON_CACHE_BYTES);
        } catch (Exception ignored) {
            try { tmp.delete(); } catch (Exception ignored2) {}
        }
    }

    private static String normalizeImageKey(String convId, String remotePath, boolean isThumb) {
        String c = convId == null ? "" : convId.trim();
        String p = ApiClient.cleanRemotePath(remotePath);
        String hex = DeviceIdentity.sha256Hex((c + "|" + p).getBytes(StandardCharsets.UTF_8));
        return isThumb ? ("t_" + hex) : hex;
    }

    public static String extFromMimeOrPath(String mime, String remotePath) {
        if (mime != null) {
            String m = mime.toLowerCase(Locale.US);
            if (m.contains("jpeg") || m.contains("jpg")) return "jpg";
            if (m.contains("webp")) return "webp";
            if (m.contains("gif")) return "gif";
            if (m.contains("bmp")) return "bmp";
            if (m.contains("png")) return "png";
        }
        if (remotePath != null) {
            String low = remotePath.toLowerCase(Locale.US);
            for (String e : IMG_EXTS) {
                if (low.endsWith("." + e)) return e.equals("jpeg") ? "jpg" : e;
            }
        }
        return "png";
    }

    public static String mimeFromFileName(String name) {
        if (name == null) return "image/png";
        String low = name.toLowerCase(Locale.US);
        if (low.endsWith(".jpg") || low.endsWith(".jpeg")) return "image/jpeg";
        if (low.endsWith(".webp")) return "image/webp";
        if (low.endsWith(".gif")) return "image/gif";
        if (low.endsWith(".bmp")) return "image/bmp";
        return "image/png";
    }

    /** Finds ONLY the full-resolution original cached file (safe for Gallery Save / Share). */
    public File findCachedImageFile(String convId, String remotePath) {
        return findCachedVariant(convId, remotePath, false);
    }

    public File findCachedVariant(String convId, String remotePath, boolean isThumb) {
        ensureDirs();
        String key = normalizeImageKey(convId, remotePath, isThumb);
        for (String ext : IMG_EXTS) {
            File f = new File(imgDir, key + "." + ext);
            if (f.isFile() && f.length() > 0) {
                touchIfStale(f);
                return f;
            }
        }
        return null;
    }

    public String getCachedImageUrl(String convId, String remotePath) {
        // Prefer full-res if already cached, else fall back to fast thumbnail
        File full = findCachedVariant(convId, remotePath, false);
        if (full != null) return IMG_URL_PREFIX + full.getName();
        File th = findCachedVariant(convId, remotePath, true);
        return th != null ? (IMG_URL_PREFIX + th.getName()) : "";
    }

    public String getCachedFullImageUrl(String convId, String remotePath) {
        File full = findCachedVariant(convId, remotePath, false);
        return full != null ? (IMG_URL_PREFIX + full.getName()) : "";
    }

    public File resolveInterceptedImage(String fileName) {
        if (fileName == null || fileName.isEmpty()) return null;
        if (!fileName.matches("(?:t_)?[a-f0-9]{64}\\.(png|jpg|jpeg|webp|gif|bmp)")) return null;
        File f = new File(imgDir, fileName);
        if (f.isFile() && f.length() > 0) {
            touchIfStale(f);
            return f;
        }
        return null;
    }

    public String saveImageBytes(String convId, String remotePath, String mime, byte[] bytes) {
        return saveImageBytes(convId, remotePath, false, mime, bytes);
    }

    public String saveImageBytes(String convId, String remotePath, boolean isThumb, String mime, byte[] bytes) {
        if (bytes == null || bytes.length == 0) return "";
        ensureDirs();
        String key = normalizeImageKey(convId, remotePath, isThumb);
        String ext = extFromMimeOrPath(mime, remotePath);
        // Remove any prior extension variant for the same logical key
        for (String oldExt : IMG_EXTS) {
            if (!oldExt.equals(ext)) {
                File old = new File(imgDir, key + "." + oldExt);
                if (old.exists()) old.delete();
            }
        }
        File target = new File(imgDir, key + "." + ext);
        File tmp = new File(imgDir, target.getName() + ".tmp." + Thread.currentThread().getId());
        try {
            try (FileOutputStream fos = new FileOutputStream(tmp)) {
                fos.write(bytes);
                fos.flush();
            }
            if (!tmp.renameTo(target)) {
                try (FileOutputStream fos = new FileOutputStream(target)) {
                    fos.write(bytes);
                    fos.flush();
                }
                tmp.delete();
            }
            evictIfNeeded(imgDir, MAX_IMG_CACHE_BYTES);
            return IMG_URL_PREFIX + target.getName();
        } catch (Exception ignored) {
            try { tmp.delete(); } catch (Exception ignored2) {}
            return "";
        }
    }

    public File createTempImageFile() {
        ensureDirs();
        return new File(imgDir, "p2p_dl_" + System.nanoTime() + "_" + Thread.currentThread().getId() + ".tmp");
    }

    public String commitImageTempFile(String convId, String remotePath, boolean isThumb, String mime, File tmpFile) {
        if (tmpFile == null || !tmpFile.isFile() || tmpFile.length() <= 0) {
            if (tmpFile != null) { try { tmpFile.delete(); } catch (Exception ignored) {} }
            return "";
        }
        ensureDirs();
        String key = normalizeImageKey(convId, remotePath, isThumb);
        String ext = extFromMimeOrPath(mime, remotePath);
        for (String oldExt : IMG_EXTS) {
            if (!oldExt.equals(ext)) {
                File old = new File(imgDir, key + "." + oldExt);
                if (old.exists()) old.delete();
            }
        }
        File target = new File(imgDir, key + "." + ext);
        try {
            if (target.exists()) target.delete();
            if (!tmpFile.renameTo(target)) {
                try (FileInputStream in = new FileInputStream(tmpFile);
                     FileOutputStream out = new FileOutputStream(target)) {
                    byte[] buf = new byte[65536];
                    int n;
                    while ((n = in.read(buf)) != -1) out.write(buf, 0, n);
                    out.flush();
                }
                tmpFile.delete();
            }
            evictIfNeeded(imgDir, MAX_IMG_CACHE_BYTES);
            return IMG_URL_PREFIX + target.getName();
        } catch (Exception ignored) {
            try { tmpFile.delete(); } catch (Exception ignored2) {}
            return "";
        }
    }

    public void deleteCachedImage(String convId, String remotePath) {
        ensureDirs();
        for (boolean isThumb : new boolean[]{false, true}) {
            String key = normalizeImageKey(convId, remotePath, isThumb);
            for (String ext : IMG_EXTS) {
                File f = new File(imgDir, key + "." + ext);
                if (f.exists()) f.delete();
            }
        }
    }

    public String readCachedImageAsDataUri(String convId, String remotePath) {
        File f = findCachedVariant(convId, remotePath, false);
        if (f == null) f = findCachedVariant(convId, remotePath, true);
        if (f == null) return "";
        try (FileInputStream fis = new FileInputStream(f)) {
            ByteArrayOutputStream bos = new ByteArrayOutputStream((int) Math.min(f.length(), 1048576));
            byte[] buf = new byte[16384];
            int n;
            while ((n = fis.read(buf)) != -1) {
                bos.write(buf, 0, n);
            }
            String mime = mimeFromFileName(f.getName());
            return "data:" + mime + ";base64," + Base64.encodeToString(bos.toByteArray(), Base64.NO_WRAP);
        } catch (Exception ignored) {
            return "";
        }
    }

    public JSONObject getStatsJson() {
        long imgBytes = 0L;
        int imgCount = 0;
        File[] imgs = imgDir.listFiles();
        if (imgs != null) {
            for (File f : imgs) {
                if (f.isFile() && !f.getName().contains(".tmp.")) {
                    imgBytes += f.length();
                    imgCount++;
                }
            }
        }
        long jsonBytes = 0L;
        int convCount = 0;
        File[] jsons = jsonDir.listFiles();
        if (jsons != null) {
            for (File f : jsons) {
                if (f.isFile() && !f.getName().contains(".tmp.")) {
                    jsonBytes += f.length();
                    if (f.getName().startsWith("k_")) convCount++;
                }
            }
        }
        JSONObject obj = new JSONObject();
        try {
            obj.put("total_bytes", imgBytes + jsonBytes);
            obj.put("image_bytes", imgBytes);
            obj.put("json_bytes", jsonBytes);
            obj.put("image_count", imgCount);
            obj.put("conv_count", convCount);
        } catch (Exception ignored) {
        }
        return obj;
    }

    public void clearAll() {
        clearDir(imgDir);
        clearDir(jsonDir);
    }

    private static void clearDir(File dir) {
        if (dir == null || !dir.isDirectory()) return;
        File[] files = dir.listFiles();
        if (files == null) return;
        for (File f : files) {
            try { f.delete(); } catch (Exception ignored) {}
        }
    }

    private static void touchIfStale(File f) {
        long now = System.currentTimeMillis();
        if (now - f.lastModified() > 60_000L) {
            try { f.setLastModified(now); } catch (Exception ignored) {}
        }
    }

    private static void evictIfNeeded(File dir, long maxBytes) {
        File[] files = dir.listFiles();
        if (files == null || files.length == 0) return;
        long total = 0L;
        for (File f : files) {
            if (f.isFile() && !f.getName().contains(".tmp.")) total += f.length();
        }
        if (total <= maxBytes) return;
        Arrays.sort(files, Comparator.comparingLong(File::lastModified));
        long target = (long) (maxBytes * 0.80);
        for (File f : files) {
            if (total <= target) break;
            if (!f.isFile() || f.getName().contains(".tmp.")) continue;
            // Never evict bootstrap/active_conv metadata
            String n = f.getName();
            if ("bootstrap.json".equals(n) || "active_conv.json".equals(n)) continue;
            long len = f.length();
            if (f.delete()) total -= len;
        }
    }
}
