package com.tripplanner.companion;

import android.app.Activity;
import android.content.ContentResolver;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;

import androidx.activity.result.ActivityResult;

import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.ActivityCallback;
import com.getcapacitor.annotation.CapacitorPlugin;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.regex.Pattern;

@CapacitorPlugin(name = "TripBackupFiles")
public class TripBackupFilesPlugin extends Plugin {
    private static final long MAX_BACKUP_BYTES = 64L * 1024L * 1024L;
    private static final int COPY_BUFFER_BYTES = 64 * 1024;
    private static final String EXPORT_DIRECTORY = "trip-planner/mobile-backup-export/v1";
    private static final Pattern UUID_JSON_NAME = Pattern.compile(
        "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\\.json$"
    );
    private static final Pattern LOWER_SHA256 = Pattern.compile("^[0-9a-f]{64}$");

    private final Object exportLock = new Object();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ExecutorService ioExecutor = Executors.newSingleThreadExecutor(runnable ->
        new Thread(runnable, "TripBackupFilesIO")
    );
    private boolean exportInProgress;

    @PluginMethod
    public void saveBackup(PluginCall call) {
        String cacheFileName = call.getString("cacheFileName");
        Integer expectedByteSize = call.getInt("expectedByteSize");
        String expectedSha256 = call.getString("expectedSha256");

        if (cacheFileName == null || !UUID_JSON_NAME.matcher(cacheFileName).matches()
            || expectedByteSize == null || expectedByteSize <= 0 || expectedByteSize > MAX_BACKUP_BYTES
            || expectedSha256 == null || !LOWER_SHA256.matcher(expectedSha256).matches()) {
            call.reject("备份导出参数无效。", "INVALID_ARGUMENT");
            return;
        }
        if (!beginExport()) {
            call.reject("已有备份导出正在进行。", "BUSY");
            return;
        }

        call.setKeepAlive(true);
        try {
            ioExecutor.execute(() -> {
                try {
                    File source = resolveBackupSource(cacheFileName);
                    verifyBackup(source, expectedByteSize, expectedSha256);
                    mainHandler.post(() -> launchSavePicker(call, cacheFileName));
                } catch (IOException | NoSuchAlgorithmException | SecurityException ex) {
                    mainHandler.post(() -> finishWithError(call, "SOURCE_INVALID", "备份文件无法通过完整性校验。"));
                }
            });
        } catch (RuntimeException ex) {
            finishWithError(call, "EXPORT_UNAVAILABLE", "无法启动备份导出。");
        }
    }

    private void launchSavePicker(PluginCall call, String cacheFileName) {
        Activity activity = getActivity();
        if (!isExportInProgress() || activity == null || activity.isFinishing()
            || (Build.VERSION.SDK_INT >= 17 && activity.isDestroyed())) {
            finishWithError(call, "PICKER_UNAVAILABLE", "无法打开系统文件保存窗口。");
            return;
        }

        String backupId = cacheFileName.substring(0, cacheFileName.length() - ".json".length());
        Intent intent = new Intent(Intent.ACTION_CREATE_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("application/json");
        intent.putExtra(Intent.EXTRA_TITLE, "trip-backup-" + backupId + ".json");
        try {
            startActivityForResult(call, intent, "saveBackupResult");
        } catch (RuntimeException ex) {
            finishWithError(call, "PICKER_UNAVAILABLE", "无法打开系统文件保存窗口。");
        }
    }

    @ActivityCallback
    public void saveBackupResult(PluginCall call, ActivityResult result) {
        if (call == null) {
            return;
        }

        Intent resultIntent = result.getData();
        Uri destination = resultIntent == null ? null : resultIntent.getData();
        if (result.getResultCode() != Activity.RESULT_OK || destination == null) {
            finishWithResult(call, true);
            return;
        }

        String cacheFileName = call.getString("cacheFileName");
        Integer expectedByteSize = call.getInt("expectedByteSize");
        String expectedSha256 = call.getString("expectedSha256");
        if (cacheFileName == null || expectedByteSize == null || expectedSha256 == null) {
            finishWithError(call, "INVALID_ARGUMENT", "备份导出参数无效。");
            return;
        }

        try {
            ioExecutor.execute(() -> {
                try {
                    File source = resolveBackupSource(cacheFileName);
                    copyAndVerify(source, destination, expectedByteSize, expectedSha256);
                    mainHandler.post(() -> finishWithResult(call, false));
                } catch (IOException | NoSuchAlgorithmException | SecurityException ex) {
                    mainHandler.post(() -> finishWithError(
                        call,
                        "DESTINATION_WRITE_FAILED",
                        "保存未确认成功；所选位置可能留下不完整文件，手机中的原备份未更改。"
                    ));
                }
            });
        } catch (RuntimeException ex) {
            finishWithError(
                call,
                "DESTINATION_WRITE_FAILED",
                "保存未确认成功；所选位置可能留下不完整文件，手机中的原备份未更改。"
            );
        }
    }

    private File resolveBackupSource(String cacheFileName) throws IOException {
        if (cacheFileName == null || !UUID_JSON_NAME.matcher(cacheFileName).matches()) {
            throw new IOException("Invalid cache filename");
        }

        File cacheRoot = getContext().getCacheDir().getCanonicalFile();
        File exportRoot = new File(cacheRoot, EXPORT_DIRECTORY).getCanonicalFile();
        File source = new File(exportRoot, cacheFileName).getCanonicalFile();
        String cacheRootPath = cacheRoot.getPath();
        String exportRootPath = exportRoot.getPath();
        File parent = source.getParentFile();
        if (!exportRoot.isDirectory() || !exportRootPath.startsWith(cacheRootPath + File.separator)
            || !source.isFile() || parent == null || !parent.equals(exportRoot)
            || !source.getName().equals(cacheFileName)) {
            throw new IOException("Backup source is unavailable");
        }
        return source;
    }

    private void verifyBackup(File source, long expectedByteSize, String expectedSha256)
        throws IOException, NoSuchAlgorithmException {
        if (!source.isFile() || source.length() != expectedByteSize || expectedByteSize <= 0
            || expectedByteSize > MAX_BACKUP_BYTES || !LOWER_SHA256.matcher(expectedSha256).matches()) {
            throw new IOException("Backup metadata mismatch");
        }

        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        long byteCount = 0;
        byte[] buffer = new byte[COPY_BUFFER_BYTES];
        try (InputStream input = new BufferedInputStream(new FileInputStream(source))) {
            int read;
            while ((read = input.read(buffer)) != -1) {
                byteCount += read;
                if (byteCount > expectedByteSize) {
                    throw new IOException("Backup exceeds declared size");
                }
                digest.update(buffer, 0, read);
            }
        }
        if (byteCount != expectedByteSize || !MessageDigest.isEqual(digest.digest(), parseSha256(expectedSha256))) {
            throw new IOException("Backup digest mismatch");
        }
    }

    private void copyAndVerify(File source, Uri destination, long expectedByteSize, String expectedSha256)
        throws IOException, NoSuchAlgorithmException {
        ContentResolver resolver = getContext().getContentResolver();
        MessageDigest digest = MessageDigest.getInstance("SHA-256");
        long byteCount = 0;
        byte[] buffer = new byte[COPY_BUFFER_BYTES];
        try (
            InputStream input = new BufferedInputStream(new FileInputStream(source));
            OutputStream output = resolver.openOutputStream(destination, "w")
        ) {
            if (output == null) {
                throw new IOException("Destination is not writable");
            }
            BufferedOutputStream bufferedOutput = new BufferedOutputStream(output);
            int read;
            while ((read = input.read(buffer)) != -1) {
                byteCount += read;
                if (byteCount > expectedByteSize || byteCount > MAX_BACKUP_BYTES) {
                    throw new IOException("Backup exceeds declared size");
                }
                digest.update(buffer, 0, read);
                bufferedOutput.write(buffer, 0, read);
            }
            bufferedOutput.flush();
        }

        if (byteCount != expectedByteSize || !MessageDigest.isEqual(digest.digest(), parseSha256(expectedSha256))) {
            throw new IOException("Backup digest mismatch");
        }
    }

    private byte[] parseSha256(String hex) throws IOException {
        if (hex == null || !LOWER_SHA256.matcher(hex).matches()) {
            throw new IOException("Invalid digest");
        }
        byte[] bytes = new byte[hex.length() / 2];
        for (int i = 0; i < bytes.length; i++) {
            int high = Character.digit(hex.charAt(i * 2), 16);
            int low = Character.digit(hex.charAt(i * 2 + 1), 16);
            if (high < 0 || low < 0) {
                throw new IOException("Invalid digest");
            }
            bytes[i] = (byte) ((high << 4) + low);
        }
        return bytes;
    }

    private boolean beginExport() {
        synchronized (exportLock) {
            if (exportInProgress) {
                return false;
            }
            exportInProgress = true;
            return true;
        }
    }

    private boolean isExportInProgress() {
        synchronized (exportLock) {
            return exportInProgress;
        }
    }

    private void finishWithResult(PluginCall call, boolean cancelled) {
        finishExport();
        call.setKeepAlive(false);
        JSObject result = new JSObject();
        result.put("cancelled", cancelled);
        call.resolve(result);
    }

    private void finishWithError(PluginCall call, String code, String message) {
        finishExport();
        call.setKeepAlive(false);
        call.reject(message, code);
    }

    private void finishExport() {
        synchronized (exportLock) {
            exportInProgress = false;
        }
    }

    @Override
    protected void handleOnDestroy() {
        ioExecutor.shutdownNow();
        finishExport();
        super.handleOnDestroy();
    }
}
