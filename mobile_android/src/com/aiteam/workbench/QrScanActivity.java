package com.aiteam.workbench;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.ImageFormat;
import android.graphics.Paint;
import android.graphics.RectF;
import android.graphics.SurfaceTexture;
import android.graphics.drawable.GradientDrawable;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.util.Size;
import android.view.Gravity;
import android.view.Surface;
import android.view.TextureView;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.MultiFormatReader;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.HybridBinarizer;

import java.nio.ByteBuffer;
import java.util.Arrays;
import java.util.Collections;
import java.util.EnumMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Pure Android Camera2 + ZXing offline QR scanner (works on Android & HarmonyOS with zero GMS).
 */
public final class QrScanActivity extends Activity {
    public static final String EXTRA_QR_RESULT = "qr_result";
    private static final int REQ_CAMERA = 101;
    private static final int REQ_PICK_IMAGE = 102;

    private TextureView textureView;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private ImageReader imageReader;
    private HandlerThread bgThread;
    private Handler bgHandler;
    private MultiFormatReader qrReader;
    private final AtomicBoolean found = new AtomicBoolean(false);
    private boolean torchOn = false;
    private CaptureRequest.Builder previewBuilder;
    private TextView torchBtn;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        qrReader = new MultiFormatReader();
        Map<DecodeHintType, Object> hints = new EnumMap<>(DecodeHintType.class);
        hints.put(DecodeHintType.POSSIBLE_FORMATS, Collections.singletonList(BarcodeFormat.QR_CODE));
        hints.put(DecodeHintType.CHARACTER_SET, "UTF-8");
        qrReader.setHints(hints);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);

        textureView = new TextureView(this);
        root.addView(textureView, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        root.addView(new FinderOverlay(this), new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT));

        // Top bar
        LinearLayout topBar = new LinearLayout(this);
        topBar.setOrientation(LinearLayout.HORIZONTAL);
        topBar.setGravity(Gravity.CENTER_VERTICAL);
        int pad = dp(16);
        topBar.setPadding(pad, dp(40), pad, dp(12));

        TextView backBtn = new TextView(this);
        backBtn.setText("← 返回");
        backBtn.setTextColor(Color.WHITE);
        backBtn.setTextSize(16);
        backBtn.setPadding(dp(10), dp(6), dp(14), dp(6));
        backBtn.setOnClickListener(v -> finish());
        topBar.addView(backBtn);

        TextView title = new TextView(this);
        title.setText("扫描电脑端配对二维码");
        title.setTextColor(Color.WHITE);
        title.setTextSize(16);
        title.setGravity(Gravity.CENTER);
        LinearLayout.LayoutParams tp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        topBar.addView(title, tp);

        torchBtn = new TextView(this);
        torchBtn.setText("手电筒");
        torchBtn.setTextColor(Color.parseColor("#8CF0B6"));
        torchBtn.setTextSize(14);
        torchBtn.setPadding(dp(10), dp(6), dp(6), dp(6));
        torchBtn.setOnClickListener(v -> toggleTorch());
        topBar.addView(torchBtn);

        root.addView(topBar, new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.TOP));

        LinearLayout bottomBox = new LinearLayout(this);
        bottomBox.setOrientation(LinearLayout.VERTICAL);
        bottomBox.setGravity(Gravity.CENTER_HORIZONTAL);
        FrameLayout.LayoutParams bp = new FrameLayout.LayoutParams(
                FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM);
        bp.bottomMargin = dp(48);

        TextView galleryBtn = new TextView(this);
        galleryBtn.setText("🖼 从相册选择二维码图片");
        galleryBtn.setTextColor(Color.WHITE);
        galleryBtn.setTextSize(14.5f);
        galleryBtn.setPadding(dp(20), dp(11), dp(20), dp(11));
        GradientDrawable pillBg = new GradientDrawable();
        pillBg.setColor(Color.parseColor("#DD07C160"));
        pillBg.setCornerRadius(dp(24));
        galleryBtn.setBackground(pillBg);
        galleryBtn.setOnClickListener(v -> openGalleryPicker());
        LinearLayout.LayoutParams gp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        gp.bottomMargin = dp(14);
        bottomBox.addView(galleryBtn, gp);

        TextView hint = new TextView(this);
        hint.setText("对准电脑二维码，或点击上方按钮从相册截图识别");
        hint.setTextColor(Color.parseColor("#E5E7EB"));
        hint.setTextSize(12.5f);
        hint.setGravity(Gravity.CENTER);
        bottomBox.addView(hint);

        root.addView(bottomBox, bp);

        setContentView(root);
    }

    private void openGalleryPicker() {
        Intent i = new Intent(Intent.ACTION_GET_CONTENT);
        i.setType("image/*");
        i.addCategory(Intent.CATEGORY_OPENABLE);
        startActivityForResult(Intent.createChooser(i, "选择包含配对二维码的图片"), REQ_PICK_IMAGE);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_PICK_IMAGE && resultCode == RESULT_OK && data != null) {
            Uri uri = data.getData();
            if (uri != null) {
                Toast.makeText(this, "正在识别图片中的二维码…", Toast.LENGTH_SHORT).show();
                new Thread(() -> {
                    String qr = QrImageDecoder.decodeFromUri(QrScanActivity.this, uri);
                    runOnUiThread(() -> {
                        if (!qr.isEmpty() && found.compareAndSet(false, true)) {
                            Intent out = new Intent();
                            out.putExtra(EXTRA_QR_RESULT, qr);
                            setResult(RESULT_OK, out);
                            finish();
                        } else if (qr.isEmpty()) {
                            Toast.makeText(QrScanActivity.this, "未在所选图片中识别到二维码，可截图放大后重试", Toast.LENGTH_LONG).show();
                        }
                    });
                }, "qr-img-decode").start();
            }
        }
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    @Override
    protected void onResume() {
        super.onResume();
        startBgThread();
        if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
            return;
        }
        if (textureView.isAvailable()) {
            openCamera();
        } else {
            textureView.setSurfaceTextureListener(new TextureView.SurfaceTextureListener() {
                @Override
                public void onSurfaceTextureAvailable(SurfaceTexture surface, int width, int height) {
                    openCamera();
                }
                @Override public void onSurfaceTextureSizeChanged(SurfaceTexture s, int w, int h) {}
                @Override public boolean onSurfaceTextureDestroyed(SurfaceTexture s) { return true; }
                @Override public void onSurfaceTextureUpdated(SurfaceTexture s) {}
            });
        }
    }

    @Override
    protected void onPause() {
        closeCamera();
        stopBgThread();
        super.onPause();
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        if (requestCode == REQ_CAMERA) {
            if (grantResults.length > 0 && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
                if (textureView.isAvailable()) openCamera();
            } else {
                Toast.makeText(this, "未授予相机权限，可直接点击下方「从相册选择二维码图片」", Toast.LENGTH_LONG).show();
            }
        }
    }

    private void startBgThread() {
        bgThread = new HandlerThread("qr-camera");
        bgThread.start();
        bgHandler = new Handler(bgThread.getLooper());
    }

    private void stopBgThread() {
        if (bgThread != null) {
            bgThread.quitSafely();
            try {
                bgThread.join(500);
            } catch (InterruptedException ignored) {
            }
            bgThread = null;
            bgHandler = null;
        }
    }

    private void openCamera() {
        try {
            CameraManager cm = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
            String backId = null;
            Size bestSize = new Size(1280, 720);
            for (String cid : cm.getCameraIdList()) {
                CameraCharacteristics cc = cm.getCameraCharacteristics(cid);
                Integer facing = cc.get(CameraCharacteristics.LENS_FACING);
                if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                    backId = cid;
                    StreamConfigurationMap map = cc.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
                    if (map != null) {
                        Size[] sizes = map.getOutputSizes(ImageFormat.YUV_420_888);
                        if (sizes != null) {
                            for (Size s : sizes) {
                                if (s.getWidth() >= 640 && s.getWidth() <= 1280 && s.getHeight() >= 480 && s.getHeight() <= 960) {
                                    bestSize = s;
                                    break;
                                }
                            }
                        }
                    }
                    break;
                }
            }
            if (backId == null && cm.getCameraIdList().length > 0) {
                backId = cm.getCameraIdList()[0];
            }
            if (backId == null) {
                Toast.makeText(this, "未找到可用摄像头", Toast.LENGTH_SHORT).show();
                finish();
                return;
            }

            final Size chosen = bestSize;
            imageReader = ImageReader.newInstance(chosen.getWidth(), chosen.getHeight(), ImageFormat.YUV_420_888, 2);
            imageReader.setOnImageAvailableListener(reader -> {
                Image img = null;
                try {
                    img = reader.acquireLatestImage();
                    if (img == null || found.get()) return;
                    decodeYuvImage(img);
                } catch (Exception ignored) {
                } finally {
                    if (img != null) img.close();
                }
            }, bgHandler);

            if (checkSelfPermission(Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) return;
            cm.openCamera(backId, new CameraDevice.StateCallback() {
                @Override
                public void onOpened(CameraDevice camera) {
                    cameraDevice = camera;
                    startPreview(chosen);
                }
                @Override
                public void onDisconnected(CameraDevice camera) {
                    camera.close();
                    cameraDevice = null;
                }
                @Override
                public void onError(CameraDevice camera, int error) {
                    camera.close();
                    cameraDevice = null;
                }
            }, bgHandler);
        } catch (Exception e) {
            Toast.makeText(this, "启动相机失败：" + e.getMessage(), Toast.LENGTH_SHORT).show();
            finish();
        }
    }

    private void startPreview(Size size) {
        try {
            SurfaceTexture st = textureView.getSurfaceTexture();
            if (st == null || cameraDevice == null) return;
            st.setDefaultBufferSize(size.getWidth(), size.getHeight());
            Surface previewSurface = new Surface(st);
            Surface readerSurface = imageReader.getSurface();

            previewBuilder = cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            previewBuilder.addTarget(previewSurface);
            previewBuilder.addTarget(readerSurface);
            previewBuilder.set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE);

            cameraDevice.createCaptureSession(Arrays.asList(previewSurface, readerSurface),
                    new CameraCaptureSession.StateCallback() {
                        @Override
                        public void onConfigured(CameraCaptureSession session) {
                            if (cameraDevice == null) return;
                            captureSession = session;
                            try {
                                captureSession.setRepeatingRequest(previewBuilder.build(), null, bgHandler);
                            } catch (Exception ignored) {
                            }
                        }
                        @Override
                        public void onConfigureFailed(CameraCaptureSession session) {}
                    }, bgHandler);
        } catch (Exception ignored) {
        }
    }

    private void toggleTorch() {
        if (captureSession == null || previewBuilder == null) return;
        torchOn = !torchOn;
        try {
            previewBuilder.set(CaptureRequest.FLASH_MODE,
                    torchOn ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
            captureSession.setRepeatingRequest(previewBuilder.build(), null, bgHandler);
            torchBtn.setText(torchOn ? "关灯" : "手电筒");
        } catch (Exception ignored) {
        }
    }

    private void decodeYuvImage(Image image) {
        Image.Plane yPlane = image.getPlanes()[0];
        ByteBuffer buf = yPlane.getBuffer();
        int width = image.getWidth();
        int height = image.getHeight();
        int rowStride = yPlane.getRowStride();

        byte[] yData = new byte[width * height];
        if (rowStride == width) {
            buf.get(yData, 0, Math.min(yData.length, buf.remaining()));
        } else {
            byte[] rowBuf = new byte[rowStride];
            for (int r = 0; r < height; r++) {
                int len = Math.min(rowStride, buf.remaining());
                buf.get(rowBuf, 0, len);
                System.arraycopy(rowBuf, 0, yData, r * width, Math.min(width, len));
            }
        }

        // Crop central square for fast accurate decode
        int side = Math.min(width, height);
        int left = (width - side) / 2;
        int top = (height - side) / 2;
        PlanarYUVLuminanceSource source = new PlanarYUVLuminanceSource(
                yData, width, height, left, top, side, side, false);
        try {
            Result res = qrReader.decodeWithState(new BinaryBitmap(new HybridBinarizer(source)));
            if (res != null && res.getText() != null && found.compareAndSet(false, true)) {
                String text = res.getText();
                runOnUiThread(() -> {
                    Intent data = new Intent();
                    data.putExtra(EXTRA_QR_RESULT, text);
                    setResult(RESULT_OK, data);
                    finish();
                });
            }
        } catch (Exception ignored) {
        } finally {
            qrReader.reset();
        }
    }

    private void closeCamera() {
        try {
            if (captureSession != null) { captureSession.close(); captureSession = null; }
            if (cameraDevice != null) { cameraDevice.close(); cameraDevice = null; }
            if (imageReader != null) { imageReader.close(); imageReader = null; }
        } catch (Exception ignored) {
        }
    }

    private static final class FinderOverlay extends View {
        private final Paint maskPaint = new Paint();
        private final Paint cornerPaint = new Paint();
        private final Paint framePaint = new Paint();

        FinderOverlay(Context ctx) {
            super(ctx);
            maskPaint.setColor(Color.parseColor("#88000000"));
            cornerPaint.setColor(Color.parseColor("#07C160"));
            cornerPaint.setStyle(Paint.Style.STROKE);
            cornerPaint.setStrokeWidth(4 * ctx.getResources().getDisplayMetrics().density);
            cornerPaint.setAntiAlias(true);
            framePaint.setColor(Color.parseColor("#44FFFFFF"));
            framePaint.setStyle(Paint.Style.STROKE);
            framePaint.setStrokeWidth(1.5f);
        }

        @Override
        protected void onDraw(Canvas canvas) {
            int w = getWidth();
            int h = getHeight();
            float box = Math.min(w, h) * 0.66f;
            float left = (w - box) / 2f;
            float top = (h - box) / 2f - h * 0.04f;
            float right = left + box;
            float bottom = top + box;

            canvas.drawRect(0, 0, w, top, maskPaint);
            canvas.drawRect(0, bottom, w, h, maskPaint);
            canvas.drawRect(0, top, left, bottom, maskPaint);
            canvas.drawRect(right, top, w, bottom, maskPaint);

            float len = box * 0.14f;
            // 4 crisp green corners
            canvas.drawLine(left, top, left + len, top, cornerPaint);
            canvas.drawLine(left, top, left, top + len, cornerPaint);
            canvas.drawLine(right - len, top, right, top, cornerPaint);
            canvas.drawLine(right, top, right, top + len, cornerPaint);
            canvas.drawLine(left, bottom, left + len, bottom, cornerPaint);
            canvas.drawLine(left, bottom - len, left, bottom, cornerPaint);
            canvas.drawLine(right - len, bottom, right, bottom, cornerPaint);
            canvas.drawLine(right, bottom - len, right, bottom, cornerPaint);
            canvas.drawRect(new RectF(left, top, right, bottom), framePaint);
        }
    }
}
