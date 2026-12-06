package com.aiteam.workbench;

import android.content.Context;
import android.os.Build;
import android.provider.Settings;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;

import org.json.JSONObject;

import java.nio.charset.StandardCharsets;
import java.security.KeyPairGenerator;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.PrivateKey;
import java.security.PublicKey;
import java.security.Signature;
import java.security.spec.ECGenParameterSpec;

/**
 * Hardware-bound device identity backed by Android Keystore ECDSA P-256 keys
 * and real system hardware properties (ANDROID_ID, brand, model, OS, ABI).
 */
public final class DeviceIdentity {
    private static final String KEYSTORE_PROVIDER = "AndroidKeyStore";
    private static final String KEY_ALIAS = "ai_team_device_ecdsa_v1";
    private static final String APP_VERSION = "1.2.1";

    private final Context appContext;
    private String androidId;
    private String publicKeyPem;
    private byte[] publicKeyDer;
    private String keyFingerprint;
    private String deviceId;

    public DeviceIdentity(Context context) {
        this.appContext = context.getApplicationContext();
        ensureInitialized();
    }

    private synchronized void ensureInitialized() {
        if (deviceId != null) {
            return;
        }
        String rawAid = "";
        try {
            rawAid = Settings.Secure.getString(appContext.getContentResolver(), Settings.Secure.ANDROID_ID);
        } catch (Exception ignored) {
        }
        if (rawAid == null || rawAid.trim().isEmpty()) {
            rawAid = (Build.BRAND + "-" + Build.MODEL + "-" + Build.BOARD).replaceAll("\\s+", "_");
        }
        this.androidId = rawAid.trim();

        try {
            KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
            ks.load(null);
            if (!ks.containsAlias(KEY_ALIAS)) {
                KeyPairGenerator kpg = KeyPairGenerator.getInstance(
                        KeyProperties.KEY_ALGORITHM_EC, KEYSTORE_PROVIDER);
                KeyGenParameterSpec spec = new KeyGenParameterSpec.Builder(
                        KEY_ALIAS, KeyProperties.PURPOSE_SIGN | KeyProperties.PURPOSE_VERIFY)
                        .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                        .setDigests(KeyProperties.DIGEST_SHA256)
                        .build();
                kpg.initialize(spec);
                kpg.generateKeyPair();
            }
            PublicKey pub = ks.getCertificate(KEY_ALIAS).getPublicKey();
            this.publicKeyDer = pub.getEncoded();
            String b64 = Base64.encodeToString(this.publicKeyDer, Base64.NO_WRAP);
            StringBuilder pem = new StringBuilder("-----BEGIN PUBLIC KEY-----\n");
            for (int i = 0; i < b64.length(); i += 64) {
                pem.append(b64, i, Math.min(i + 64, b64.length())).append('\n');
            }
            pem.append("-----END PUBLIC KEY-----");
            this.publicKeyPem = pem.toString();

            // Key fingerprint (matches Python compute_key_fingerprint)
            byte[] fpHash = sha256(this.publicKeyDer);
            String fpHex = toHexUpper(fpHash);
            StringBuilder fp = new StringBuilder();
            for (int i = 0; i < 32; i += 2) {
                if (i > 0) fp.append(':');
                fp.append(fpHex, i, i + 2);
            }
            this.keyFingerprint = fp.toString();

            // Deterministic device_id = sha256(android_id + "|" + spki_der)[:32]
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            md.update(this.androidId.getBytes(StandardCharsets.UTF_8));
            md.update((byte) '|');
            md.update(this.publicKeyDer);
            this.deviceId = toHexLower(md.digest()).substring(0, 32);
        } catch (Exception e) {
            throw new RuntimeException("初始化 Android Keystore 设备密钥失败: " + e.getMessage(), e);
        }
    }

    public String getAndroidId() {
        return androidId;
    }

    public String getDeviceId() {
        return deviceId;
    }

    public String getPublicKeyPem() {
        return publicKeyPem;
    }

    public String getKeyFingerprint() {
        return keyFingerprint;
    }

    public String getDefaultDeviceName() {
        String brand = safe(Build.BRAND);
        String model = safe(Build.MODEL);
        if (brand.isEmpty()) return model.isEmpty() ? "Android 手机" : model;
        if (model.toLowerCase().contains(brand.toLowerCase())) return model;
        String capBrand = brand.substring(0, 1).toUpperCase() + brand.substring(1);
        return (capBrand + " " + model).trim();
    }

    public String getPrimaryAbi() {
        if (Build.SUPPORTED_ABIS != null && Build.SUPPORTED_ABIS.length > 0) {
            return safe(Build.SUPPORTED_ABIS[0]);
        }
        return "unknown";
    }

    public JSONObject toDeviceInfoJson() {
        JSONObject obj = new JSONObject();
        try {
            obj.put("device_id", deviceId);
            obj.put("android_id", androidId);
            obj.put("device_name", getDefaultDeviceName());
            obj.put("brand", safe(Build.BRAND));
            obj.put("manufacturer", safe(Build.MANUFACTURER));
            obj.put("model", safe(Build.MODEL));
            obj.put("device_code", safe(Build.DEVICE));
            obj.put("os_version", safe(Build.VERSION.RELEASE));
            obj.put("sdk_int", Build.VERSION.SDK_INT);
            obj.put("abi", getPrimaryAbi());
            obj.put("app_version", APP_VERSION);
            obj.put("key_fingerprint", keyFingerprint);
        } catch (Exception ignored) {
        }
        return obj;
    }

    public String signBase64(byte[] message) {
        Exception lastErr = null;
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                KeyStore ks = KeyStore.getInstance(KEYSTORE_PROVIDER);
                ks.load(null);
                PrivateKey priv = (PrivateKey) ks.getKey(KEY_ALIAS, null);
                Signature sig = Signature.getInstance("SHA256withECDSA");
                sig.initSign(priv);
                sig.update(message);
                byte[] derSig = sig.sign();
                return Base64.encodeToString(derSig, Base64.NO_WRAP);
            } catch (Exception e) {
                lastErr = e;
                try { Thread.sleep(40); } catch (InterruptedException ignored) {}
            }
        }
        throw new RuntimeException("ECDSA 签名失败: " + (lastErr != null ? lastErr.getMessage() : "unknown"), lastErr);
    }

    public static byte[] sha256(byte[] data) {
        try {
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            return md.digest(data != null ? data : new byte[0]);
        } catch (Exception e) {
            throw new RuntimeException(e);
        }
    }

    public static String sha256Hex(byte[] data) {
        return toHexLower(sha256(data));
    }

    private static String toHexLower(byte[] bytes) {
        StringBuilder sb = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            sb.append(String.format("%02x", b & 0xFF));
        }
        return sb.toString();
    }

    private static String toHexUpper(byte[] bytes) {
        StringBuilder sb = new StringBuilder(bytes.length * 2);
        for (byte b : bytes) {
            sb.append(String.format("%02X", b & 0xFF));
        }
        return sb.toString();
    }

    private static String safe(String s) {
        return s == null ? "" : s.trim();
    }
}
