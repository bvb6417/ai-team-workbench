package com.aiteam.workbench;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.SharedPreferences;
import android.media.AudioAttributes;
import android.media.AudioFocusRequest;
import android.media.AudioManager;
import android.media.MediaPlayer;
import android.os.Build;
import android.os.Bundle;
import android.speech.tts.TextToSpeech;
import android.speech.tts.UtteranceProgressListener;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileOutputStream;
import java.util.HashSet;
import java.util.Iterator;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Native real-time streaming TTS engine with dual delivery channels (SSE primary + native
 * HTTP snapshot fallback) so automatic voice broadcast works reliably over both LAN and
 * remote WAN tunnels — even when the phone screen is locked or WebView JS is frozen.
 *
 * Pipeline:
 * 1. Streaming dual-track parser: extracts `[语音播报]` text sentence-by-sentence, stops at
 *    `[完整回复]`, and stays completely silent during `message_tool` activity.
 * 2. 2-stage async queue: Synthesizer thread prefetches MP3 audio from host PC `edge-tts`
 *    (`POST /api/tts`), while Player thread plays via `MediaPlayer` and seamlessly falls back
 *    to Android local `TextToSpeech` if host TTS is unreachable or offline.
 */
public final class VoiceSpeaker {
    private static final String PREFS = "aiteam_voice_prefs";

    private static final Pattern VOICE_HDR_RE = Pattern.compile(
            "^\\s*(?:\\*\\*)?[\\[【]\\s*语音播报\\s*[\\]】](?:\\*\\*)?\\s*[:：]?\\s*"
    );
    private static final Pattern FULL_HDR_RE = Pattern.compile(
            "(?:\\*\\*)?[\\[【]\\s*完整回复\\s*[\\]】](?:\\*\\*)?\\s*[:：]?"
    );
    private static final Pattern CODE_BLOCK_RE = Pattern.compile("```[\\s\\S]*?```");
    private static final Pattern MD_LINK_RE = Pattern.compile("!?\\[([^\\]]+)\\]\\([^)]+\\)");
    private static final Pattern URL_RE = Pattern.compile("https?://\\S+");
    private static final Pattern WIN_PATH_RE = Pattern.compile("[A-Za-z]:\\\\[^\\s\\)\\]\"'，。！？；]+");
    private static final Pattern SPEAKABLE_RE = Pattern.compile("[\\u4e00-\\u9fffA-Za-z0-9]");

    public interface StateListener {
        void onVoiceStateChanged(JSONObject stateJson);
    }

    private static final class SpeechJob {
        final int epoch;
        final String msgId;
        final String text;

        SpeechJob(int epoch, String msgId, String text) {
            this.epoch = epoch;
            this.msgId = msgId;
            this.text = text;
        }
    }

    private static final class PreparedAudio {
        final SpeechJob job;
        final File mp3File; // null => use Android local TextToSpeech fallback

        PreparedAudio(SpeechJob job, File mp3File) {
            this.job = job;
            this.mp3File = mp3File;
        }
    }

    private static final class StreamMsgState {
        static final int PHASE_DETECTING = 0;
        static final int PHASE_IN_VOICE = 1;
        static final int PHASE_DONE_VOICE = 2;
        static final int PHASE_FALLBACK_PLAIN = 3;

        final String msgId;
        final StringBuilder raw = new StringBuilder();
        int phase = PHASE_DETECTING;
        int cursor = 0;
        boolean emittedAny = false;

        StreamMsgState(String msgId) {
            this.msgId = msgId;
        }
    }

    private final Context ctx;
    private final ApiClient apiClient;
    private final StateListener stateListener;
    private final SharedPreferences prefs;
    private final File ttsCacheDir;

    private volatile boolean voiceModeEnabled;
    private volatile String voiceName;
    private volatile String rateStr;
    private volatile String enginePref; // "auto" | "local"
    private volatile String activeConvId = "";

    private volatile boolean speaking = false;
    private volatile String speakingMsgId = "";
    private volatile String activeEngineUsed = "";

    private volatile long lastSseActivityMs = 0L;
    private volatile long awaitingReplyUntilMs = 0L;
    private volatile long turnDispatchedMs = 0L;
    private volatile boolean receivedAgentForPendingTurn = false;

    private final AtomicBoolean destroyed = new AtomicBoolean(false);
    private final AtomicInteger playbackEpoch = new AtomicInteger(0);
    private final AtomicInteger fileSeq = new AtomicInteger(0);

    private final LinkedBlockingQueue<SpeechJob> synthQueue = new LinkedBlockingQueue<>();
    private final LinkedBlockingQueue<PreparedAudio> playQueue = new LinkedBlockingQueue<>(3);

    private final Object streamLock = new Object();
    private final LinkedHashMap<String, StreamMsgState> streamStates = new LinkedHashMap<>();
    private final HashSet<String> seenBaselineIds = new HashSet<>();

    private final Object watchSignal = new Object();

    private final Object mediaLock = new Object();
    private volatile MediaPlayer activePlayer = null;
    private volatile CountDownLatch activePlayLatch = null;

    private final Object ttsLock = new Object();
    private volatile TextToSpeech localTts = null;
    private volatile boolean localTtsReady = false;
    private volatile CountDownLatch localTtsInitLatch = null;
    private volatile CountDownLatch localTtsPlayLatch = null;
    private volatile String localTtsUtteranceId = "";

    private final AudioManager audioManager;
    private AudioFocusRequest audioFocusRequest = null;
    private boolean hasAudioFocus = false;

    private final Thread synthThread;
    private final Thread playThread;
    private final Thread watchThread;

    private final BroadcastReceiver noisyReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (intent != null && AudioManager.ACTION_AUDIO_BECOMING_NOISY.equals(intent.getAction())) {
                // Headphones disconnected -> stop speaking immediately to protect user privacy
                stopPlayback();
            }
        }
    };
    private boolean noisyRegistered = false;

    public VoiceSpeaker(Context context, ApiClient apiClient, StateListener stateListener) {
        this.ctx = context.getApplicationContext();
        this.apiClient = apiClient;
        this.stateListener = stateListener;
        this.prefs = this.ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        this.audioManager = (AudioManager) this.ctx.getSystemService(Context.AUDIO_SERVICE);

        this.voiceModeEnabled = prefs.getBoolean("enabled", false);
        this.voiceName = prefs.getString("voice", "zh-CN-XiaoxiaoNeural");
        this.rateStr = prefs.getString("rate", "+10%");
        this.enginePref = prefs.getString("engine", "auto");

        this.ttsCacheDir = new File(this.ctx.getCacheDir(), "voice_tts_tmp");
        if (!this.ttsCacheDir.exists()) {
            this.ttsCacheDir.mkdirs();
        }
        cleanupTempFiles();

        try {
            IntentFilter filter = new IntentFilter(AudioManager.ACTION_AUDIO_BECOMING_NOISY);
            if (Build.VERSION.SDK_INT >= 33) {
                this.ctx.registerReceiver(noisyReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
            } else {
                this.ctx.registerReceiver(noisyReceiver, filter);
            }
            noisyRegistered = true;
        } catch (Exception ignored) {
        }

        VoiceKeepAliveService.setControlCallback(new VoiceKeepAliveService.ControlCallback() {
            @Override
            public void onStopPlayback() {
                stopPlayback();
            }

            @Override
            public void onDisableVoiceMode() {
                setConfig(false, voiceName, rateStr, enginePref);
            }
        });

        synthThread = new Thread(this::synthLoop, "voice-synth");
        synthThread.setDaemon(true);
        synthThread.start();

        playThread = new Thread(this::playLoop, "voice-play");
        playThread.setDaemon(true);
        playThread.start();

        watchThread = new Thread(this::watchLoop, "voice-watch");
        watchThread.setDaemon(true);
        watchThread.start();
    }

    public boolean isVoiceModeEnabled() {
        return voiceModeEnabled;
    }

    public void setActiveConvId(String convId) {
        String next = convId == null ? "" : convId.trim();
        synchronized (streamLock) {
            if (!next.equals(this.activeConvId)) {
                this.activeConvId = next;
                seenBaselineIds.clear();
                streamStates.clear();
                awaitingReplyUntilMs = 0L;
                receivedAgentForPendingTurn = false;
            }
        }
    }

    /**
     * Record IDs of already-present historical messages in a conversation so polling snapshots
     * only auto-speak newly arriving AI replies.
     */
    public void seedBaseline(String convId, String msgIdsJson) {
        String cid = convId == null ? "" : convId.trim();
        if (cid.isEmpty()) return;
        synchronized (streamLock) {
            if (!cid.equals(this.activeConvId)) {
                this.activeConvId = cid;
                seenBaselineIds.clear();
                streamStates.clear();
                awaitingReplyUntilMs = 0L;
                receivedAgentForPendingTurn = false;
            }
            addBaselineIdsLocked(msgIdsJson);
        }
    }

    private void addBaselineIdsLocked(String msgIdsJson) {
        if (msgIdsJson == null || msgIdsJson.isEmpty()) return;
        try {
            JSONArray arr = new JSONArray(msgIdsJson);
            for (int i = 0; i < arr.length(); i++) {
                String id = arr.optString(i, "");
                if (!id.isEmpty()) {
                    StreamMsgState existing = streamStates.get(id);
                    if (existing == null || existing.phase == StreamMsgState.PHASE_DONE_VOICE) {
                        seenBaselineIds.add(id);
                    }
                }
            }
        } catch (Exception ignored) {
        }
    }

    public void ensureServiceIfEnabled() {
        if (voiceModeEnabled && apiClient.isPaired()) {
            VoiceKeepAliveService.startOrUpdate(
                    ctx,
                    speaking ? "正在语音播报 AI 回复…" : "朗读模式已开启 · 等待 AI 回复…",
                    speaking
            );
        }
    }

    public JSONObject getStateJson() {
        JSONObject o = new JSONObject();
        try {
            o.put("enabled", voiceModeEnabled);
            o.put("voice", voiceName);
            o.put("rate", rateStr);
            o.put("engine", enginePref);
            o.put("speaking", speaking);
            o.put("active_msg_id", speakingMsgId);
            o.put("active_engine", activeEngineUsed);
        } catch (Exception ignored) {
        }
        return o;
    }

    public void setConfig(boolean enabled, String voice, String rate, String engine) {
        boolean prevEnabled = this.voiceModeEnabled;
        this.voiceModeEnabled = enabled;
        if (voice != null && !voice.trim().isEmpty()) {
            this.voiceName = voice.trim();
        }
        if (rate != null && !rate.trim().isEmpty()) {
            this.rateStr = rate.trim();
        }
        if ("local".equals(engine) || "auto".equals(engine)) {
            this.enginePref = engine;
        }
        prefs.edit()
                .putBoolean("enabled", this.voiceModeEnabled)
                .putString("voice", this.voiceName)
                .putString("rate", this.rateStr)
                .putString("engine", this.enginePref)
                .apply();

        if (this.voiceModeEnabled) {
            VoiceKeepAliveService.startOrUpdate(
                    ctx,
                    speaking ? "正在语音播报 AI 回复…" : "朗读模式已开启 · 等待 AI 回复…",
                    speaking
            );
        } else {
            awaitingReplyUntilMs = 0L;
            if (prevEnabled || speaking) {
                stopPlayback();
            }
            synchronized (streamLock) {
                streamStates.clear();
            }
            VoiceKeepAliveService.stopService(ctx);
        }
        notifyStateChanged();
    }

    /**
     * Called right when user sends a new message in a conversation: stops any old speech,
     * preserves current messages in baseline, and arms the native screen-off fallback watcher.
     */
    public void notifyTurnDispatched(String convId, String existingMsgIdsJson) {
        stopPlayback();
        String cid = convId == null ? "" : convId.trim();
        synchronized (streamLock) {
            if (!cid.isEmpty() && !cid.equals(this.activeConvId)) {
                this.activeConvId = cid;
                seenBaselineIds.clear();
            }
            streamStates.clear();
            addBaselineIdsLocked(existingMsgIdsJson);
        }
        if (voiceModeEnabled && !this.activeConvId.isEmpty()) {
            armPendingTurnWatcher();
        }
    }

    public void interruptForNewTurn() {
        stopPlayback();
        synchronized (streamLock) {
            streamStates.clear();
        }
    }

    private void armPendingTurnWatcher() {
        long now = System.currentTimeMillis();
        turnDispatchedMs = now;
        receivedAgentForPendingTurn = false;
        awaitingReplyUntilMs = now + 10L * 60L * 1000L;
        synchronized (watchSignal) {
            watchSignal.notifyAll();
        }
    }

    public void stopPlayback() {
        playbackEpoch.incrementAndGet();
        synthQueue.clear();
        PreparedAudio pa;
        while ((pa = playQueue.poll()) != null) {
            deleteQuietly(pa.mp3File);
        }
        synchronized (mediaLock) {
            MediaPlayer mp = activePlayer;
            activePlayer = null;
            if (mp != null) {
                try {
                    if (mp.isPlaying()) mp.stop();
                } catch (Exception ignored) {
                }
                try {
                    mp.release();
                } catch (Exception ignored) {
                }
            }
            CountDownLatch l = activePlayLatch;
            activePlayLatch = null;
            if (l != null) l.countDown();
        }
        synchronized (ttsLock) {
            TextToSpeech tts = localTts;
            if (tts != null) {
                try {
                    tts.stop();
                } catch (Exception ignored) {
                }
            }
            CountDownLatch l = localTtsPlayLatch;
            localTtsPlayLatch = null;
            if (l != null) l.countDown();
        }
        speaking = false;
        speakingMsgId = "";
        activeEngineUsed = "";
        abandonAudioFocus();
        if (voiceModeEnabled && VoiceKeepAliveService.isRunning()) {
            VoiceKeepAliveService.startOrUpdate(ctx, "朗读模式已开启 · 等待 AI 回复…", false);
        }
        notifyStateChanged();
    }

    /**
     * Manual on-demand playback for any message bubble (works whether voice mode is ON or OFF).
     */
    public void speakMessageManual(String msgId, String rawContent) {
        if (rawContent == null || rawContent.trim().isEmpty()) {
            return;
        }
        stopPlayback();
        int epoch = playbackEpoch.get();
        String target = extractVoiceSectionOrPlain(rawContent);
        if (target.isEmpty()) return;

        StreamMsgState st = new StreamMsgState(msgId == null ? "manual" : msgId);
        st.raw.append(target);
        st.phase = StreamMsgState.PHASE_IN_VOICE;
        emitSentencesFromText(st, target, true, epoch);
    }

    /**
     * Secondary snapshot channel fed by WebView polling (`refreshActiveConversationSilent`) and
     * native screen-off `watchLoop()` whenever SSE drops or lags behind WAN tunnels.
     * Shares the exact same per-message cursor state as SSE so sentences are NEVER double-spoken.
     */
    public void onMessageSnapshot(String convId, String msgId, String status, String content) {
        if (!voiceModeEnabled || destroyed.get() || msgId == null || msgId.isEmpty()) {
            return;
        }
        String cid = convId == null ? "" : convId.trim();
        String curConv = activeConvId;
        if (!curConv.isEmpty() && !cid.isEmpty() && !curConv.equals(cid)) {
            return;
        }
        boolean isTerminal = "done".equals(status) || "stopped".equals(status) || "error".equals(status);
        String body = content == null ? "" : content;
        if (body.isEmpty() && !isTerminal) {
            return;
        }
        synchronized (streamLock) {
            if (seenBaselineIds.contains(msgId)) {
                return;
            }
            StreamMsgState st = streamStates.get(msgId);
            if (st == null) {
                if (("stopped".equals(status) || "error".equals(status)) && body.isEmpty()) {
                    seenBaselineIds.add(msgId);
                    return;
                }
                st = new StreamMsgState(msgId);
                streamStates.put(msgId, st);
                trimStreamStatesLocked();
            }
            if (st.phase == StreamMsgState.PHASE_DONE_VOICE) {
                seenBaselineIds.add(msgId);
                return;
            }
            if (("stopped".equals(status) || "error".equals(status)) && st.raw.length() == 0) {
                st.phase = StreamMsgState.PHASE_DONE_VOICE;
                seenBaselineIds.add(msgId);
                return;
            }
            if (!body.isEmpty()) {
                receivedAgentForPendingTurn = true;
                mergeFullContentLocked(st, body);
            }
            processStreamStateLocked(st, isTerminal, playbackEpoch.get());
            if (isTerminal || st.phase == StreamMsgState.PHASE_DONE_VOICE) {
                st.phase = StreamMsgState.PHASE_DONE_VOICE;
                seenBaselineIds.add(msgId);
            }
        }
    }

    /**
     * Primary SSE channel hooked directly into ApiClient.SseListener.onEvent(...) on the SSE thread.
     * Runs entirely in native Java so screen-off / WebView throttling never stops speech.
     */
    public void onSseEvent(String eventType, String jsonData) {
        if (!voiceModeEnabled || destroyed.get() || jsonData == null || jsonData.isEmpty()) {
            return;
        }
        try {
            JSONObject obj = new JSONObject(jsonData);
            String ev = eventType != null ? eventType : "";
            if (!"message_start".equals(ev)
                    && !"message_delta".equals(ev)
                    && !"message_done".equals(ev)
                    && !"message_tool".equals(ev)
                    && !"message_timeline".equals(ev)
                    && !"interaction_request".equals(ev)
                    && !"interaction_resolved".equals(ev)
                    && !"interaction_sync".equals(ev)
                    && !"batch_done".equals(ev)) {
                ev = obj.optString("type", ev);
            }
            // Requirement: stay completely silent while AI is running commands / reading files / thinking / waiting interaction
            if ("message_tool".equals(ev)
                    || "message_timeline".equals(ev)
                    || "interaction_request".equals(ev)
                    || "interaction_resolved".equals(ev)
                    || "interaction_sync".equals(ev)) {
                lastSseActivityMs = System.currentTimeMillis();
                return;
            }
            String convId = obj.optString("conversation_id", "");
            String curConv = activeConvId;
            if (!curConv.isEmpty() && !convId.isEmpty() && !curConv.equals(convId)) {
                return;
            }

            if ("batch_done".equals(ev)) {
                lastSseActivityMs = System.currentTimeMillis();
                // Allow brief grace for any trailing message_done, then disarm watcher
                if (awaitingReplyUntilMs > 0L) {
                    awaitingReplyUntilMs = Math.min(awaitingReplyUntilMs, System.currentTimeMillis() + 2500L);
                }
                return;
            }

            if ("message_start".equals(ev)) {
                lastSseActivityMs = System.currentTimeMillis();
                JSONObject m = obj.optJSONObject("message");
                if (m == null) return;
                String senderType = m.optString("sender_type", "");
                if ("user".equals(senderType)) {
                    // User sent a message (from phone OR desktop) -> arm fallback watcher
                    armPendingTurnWatcher();
                    return;
                }
                if (!"agent".equals(senderType)) return;
                String msgId = m.optString("id", "");
                if (msgId.isEmpty()) return;
                synchronized (streamLock) {
                    seenBaselineIds.remove(msgId);
                    StreamMsgState st = streamStates.get(msgId);
                    if (st == null) {
                        st = new StreamMsgState(msgId);
                        streamStates.put(msgId, st);
                        trimStreamStatesLocked();
                    }
                    String initContent = m.optString("content", "");
                    if (!initContent.isEmpty()) {
                        receivedAgentForPendingTurn = true;
                        mergeFullContentLocked(st, initContent);
                        processStreamStateLocked(st, false, playbackEpoch.get());
                    }
                }
            } else if ("message_delta".equals(ev)) {
                lastSseActivityMs = System.currentTimeMillis();
                String msgId = obj.optString("message_id", "");
                String delta = obj.optString("delta", "");
                if (msgId.isEmpty() || delta.isEmpty()) return;
                receivedAgentForPendingTurn = true;
                synchronized (streamLock) {
                    seenBaselineIds.remove(msgId);
                    StreamMsgState st = streamStates.get(msgId);
                    if (st == null) {
                        st = new StreamMsgState(msgId);
                        streamStates.put(msgId, st);
                        trimStreamStatesLocked();
                    }
                    if (st.phase == StreamMsgState.PHASE_DONE_VOICE) {
                        return;
                    }
                    st.raw.append(delta);
                    processStreamStateLocked(st, false, playbackEpoch.get());
                }
            } else if ("message_done".equals(ev)) {
                lastSseActivityMs = System.currentTimeMillis();
                JSONObject m = obj.optJSONObject("message");
                if (m == null) return;
                String senderType = m.optString("sender_type", "");
                if (!"agent".equals(senderType)) return;
                String msgId = m.optString("id", "");
                if (msgId.isEmpty()) return;
                String status = m.optString("status", "done");
                String finalContent = m.optString("content", "");
                synchronized (streamLock) {
                    StreamMsgState st = streamStates.get(msgId);
                    if (st == null) {
                        if (seenBaselineIds.contains(msgId)) return;
                        if ("stopped".equals(status) || "error".equals(status)) {
                            seenBaselineIds.add(msgId);
                            return;
                        }
                        st = new StreamMsgState(msgId);
                        streamStates.put(msgId, st);
                        trimStreamStatesLocked();
                    }
                    if (st.phase == StreamMsgState.PHASE_DONE_VOICE) {
                        seenBaselineIds.add(msgId);
                        return;
                    }
                    if (("stopped".equals(status) || "error".equals(status)) && st.raw.length() == 0) {
                        st.phase = StreamMsgState.PHASE_DONE_VOICE;
                        seenBaselineIds.add(msgId);
                        return;
                    }
                    if (!finalContent.isEmpty()) {
                        receivedAgentForPendingTurn = true;
                        mergeFullContentLocked(st, finalContent);
                    }
                    processStreamStateLocked(st, true, playbackEpoch.get());
                    st.phase = StreamMsgState.PHASE_DONE_VOICE;
                    seenBaselineIds.add(msgId);
                }
            }
        } catch (Exception ignored) {
        }
    }

    /**
     * Safely merges a full message snapshot into `st.raw` without ever re-emitting text before `st.cursor`,
     * even if the backend `.strip()`ped leading whitespace between streaming deltas and final DB save.
     */
    private static void mergeFullContentLocked(StreamMsgState st, String fullContent) {
        if (fullContent == null || fullContent.isEmpty()) return;
        String existing = st.raw.toString();
        if (existing.isEmpty()) {
            st.raw.append(fullContent);
            return;
        }
        if (fullContent.equals(existing)) {
            return;
        }
        if (fullContent.startsWith(existing)) {
            st.raw.append(fullContent.substring(existing.length()));
            return;
        }
        // Handle leading whitespace stripped on final message_done
        int leadWs = 0;
        while (leadWs < existing.length() && Character.isWhitespace(existing.charAt(leadWs))) {
            leadWs++;
        }
        if (leadWs > 0) {
            String trimmedStart = existing.substring(leadWs);
            if (!trimmedStart.isEmpty() && fullContent.startsWith(trimmedStart)) {
                st.raw.setLength(0);
                st.raw.append(fullContent);
                st.cursor = Math.max(0, st.cursor - leadWs);
                if (st.cursor > st.raw.length()) st.cursor = st.raw.length();
                return;
            }
        }
        if (st.cursor == 0 && fullContent.length() > existing.length()) {
            st.raw.setLength(0);
            st.raw.append(fullContent);
        }
    }

    private void trimStreamStatesLocked() {
        while (streamStates.size() > 24) {
            Iterator<String> it = streamStates.keySet().iterator();
            if (it.hasNext()) {
                it.next();
                it.remove();
            } else {
                break;
            }
        }
    }

    private void processStreamStateLocked(StreamMsgState st, boolean isFinal, int epoch) {
        if (st.phase == StreamMsgState.PHASE_DONE_VOICE) return;

        if (st.phase == StreamMsgState.PHASE_DETECTING) {
            String all = st.raw.toString();
            Matcher mv = VOICE_HDR_RE.matcher(all);
            if (mv.find()) {
                st.cursor = mv.end();
                st.phase = StreamMsgState.PHASE_IN_VOICE;
            } else {
                String trimmed = all.trim();
                if (!isFinal && trimmed.length() < 16 && looksLikeVoiceTagPrefix(trimmed)) {
                    return; // Wait for more characters so "[语音播报]" is never spoken aloud
                }
                st.cursor = 0;
                st.phase = StreamMsgState.PHASE_FALLBACK_PLAIN;
            }
        }

        if (st.cursor > st.raw.length()) {
            st.cursor = st.raw.length();
        }
        String rem = st.raw.substring(st.cursor);
        if (rem.isEmpty()) return;

        // Stop immediately when `[完整回复]` marker appears
        Matcher mf = FULL_HDR_RE.matcher(rem);
        if (mf.find()) {
            String tailVoice = rem.substring(0, mf.start());
            emitSentencesFromText(st, tailVoice, true, epoch);
            st.cursor = st.raw.length();
            st.phase = StreamMsgState.PHASE_DONE_VOICE;
            return;
        }

        int safeLimit = isFinal ? rem.length() : computeSafeCutLimit(rem);
        if (safeLimit <= 0) return;

        String safe = rem.substring(0, safeLimit);
        int consumed = emitSentencesFromText(st, safe, isFinal, epoch);
        if (consumed > 0) {
            st.cursor += consumed;
        }
    }

    private static boolean looksLikeVoiceTagPrefix(String s) {
        if (s.isEmpty()) return true;
        char c = s.charAt(0);
        return c == '[' || c == '【' || c == '*';
    }

    /**
     * Hold back a possible partial trailing `[完整回复]` / `【完整回复】` / `**[完整` tag while streaming
     * so half a tag is never read aloud.
     */
    private static int computeSafeCutLimit(String rem) {
        int len = rem.length();
        int scanStart = Math.max(0, len - 12);
        for (int i = len - 1; i >= scanStart; i--) {
            char c = rem.charAt(i);
            if (c == ']' || c == '】') {
                return len;
            }
            if (c == '[' || c == '【') {
                int cut = i;
                while (cut > 0 && rem.charAt(cut - 1) == '*') cut--;
                return cut;
            }
        }
        if (rem.endsWith("**") || rem.endsWith("*")) {
            int cut = len;
            while (cut > 0 && rem.charAt(cut - 1) == '*') cut--;
            return cut;
        }
        return len;
    }

    private int emitSentencesFromText(StreamMsgState st, String text, boolean flushAll, int epoch) {
        int pos = 0;
        int n = text.length();
        while (pos < n) {
            int cut = findNextSentenceEnd(text, pos, !st.emittedAny);
            if (cut > pos) {
                String seg = text.substring(pos, cut);
                if (enqueueCleanSpeech(st.msgId, seg, epoch)) {
                    st.emittedAny = true;
                }
                pos = cut;
            } else {
                break;
            }
        }
        if (flushAll && pos < n) {
            String tail = text.substring(pos);
            if (enqueueCleanSpeech(st.msgId, tail, epoch)) {
                st.emittedAny = true;
            }
            pos = n;
        }
        return pos;
    }

    private static int findNextSentenceEnd(String s, int start, boolean fastFirst) {
        int n = s.length();
        int firstCommaCut = -1;
        int lastSoftCut = -1;

        for (int i = start; i < n; i++) {
            char c = s.charAt(i);
            int curLen = i - start + 1;

            if (c == '。' || c == '！' || c == '？' || c == '!' || c == '?' || c == '；' || c == ';' || c == '\n') {
                int end = i + 1;
                while (end < n && isTrailingPunct(s.charAt(end))) {
                    end++;
                }
                if (curLen >= 2 || c == '\n') {
                    return end;
                }
            } else if (c == '.' && curLen >= 8) {
                char prev = i > start ? s.charAt(i - 1) : ' ';
                char next = (i + 1 < n) ? s.charAt(i + 1) : ' ';
                if (!Character.isDigit(prev) && (next == ' ' || next == '\n' || next == '\r')) {
                    return i + 1;
                }
            } else if (c == '，' || c == ',' || c == '、' || c == '：' || c == ':') {
                if (fastFirst && curLen >= 18 && firstCommaCut < 0) {
                    firstCommaCut = i + 1;
                }
                if (curLen >= 24) {
                    lastSoftCut = i + 1;
                }
            }

            if (curLen >= 92) {
                return lastSoftCut > start ? lastSoftCut : (i + 1);
            }
        }
        if (fastFirst && firstCommaCut > start) {
            return firstCommaCut;
        }
        return -1;
    }

    private static boolean isTrailingPunct(char c) {
        return c == '”' || c == '’' || c == '"' || c == '\'' || c == '）' || c == ')' || c == '》';
    }

    private boolean enqueueCleanSpeech(String msgId, String rawSegment, int epoch) {
        String clean = sanitizeForSpeech(rawSegment);
        if (clean.isEmpty() || !SPEAKABLE_RE.matcher(clean).find()) {
            return false;
        }
        if (epoch != playbackEpoch.get()) return false;
        synthQueue.offer(new SpeechJob(epoch, msgId, clean));
        return true;
    }

    private static String extractVoiceSectionOrPlain(String raw) {
        if (raw == null) return "";
        Matcher mv = VOICE_HDR_RE.matcher(raw);
        if (mv.find()) {
            int start = mv.end();
            Matcher mf = FULL_HDR_RE.matcher(raw);
            if (mf.find(start)) {
                return raw.substring(start, mf.start()).trim();
            }
            return raw.substring(start).trim();
        }
        return raw.trim();
    }

    private static String sanitizeForSpeech(String raw) {
        if (raw == null || raw.isEmpty()) return "";
        String s = raw;
        s = CODE_BLOCK_RE.matcher(s).replaceAll(" ");
        s = MD_LINK_RE.matcher(s).replaceAll("$1");
        s = URL_RE.matcher(s).replaceAll(" ");
        s = WIN_PATH_RE.matcher(s).replaceAll(" ");
        s = s.replaceAll("(?m)^\\s*#{1,6}\\s+", "");
        s = s.replaceAll("(?m)^\\s*>\\s*", "");
        s = s.replaceAll("(?m)^\\s*[-*•]+\\s+", "");
        s = s.replaceAll("(?m)^\\s*\\|[-:|\\s]+\\|\\s*$", " ");
        s = s.replace("**", "").replace("__", "").replace("~~", "").replace("`", "");
        s = s.replace("|", "，");
        s = s.replaceAll("[\\r\\n]+", " ");
        s = s.replaceAll("\\s{2,}", " ").trim();
        return s;
    }

    // ------------------------------------------------------------------
    // Native Screen-Off Fallback Watcher (activates ONLY when SSE is silent > 2.2s)
    // ------------------------------------------------------------------
    private void watchLoop() {
        while (!destroyed.get()) {
            try {
                long now = System.currentTimeMillis();
                String cid = activeConvId;
                boolean shouldWait = !voiceModeEnabled || !apiClient.isPaired()
                        || cid.isEmpty() || now >= awaitingReplyUntilMs;
                if (shouldWait) {
                    synchronized (watchSignal) {
                        watchSignal.wait(4000L);
                    }
                    continue;
                }

                // If SSE is actively delivering events, stay passive (zero redundant HTTP traffic)
                if (now - lastSseActivityMs < 2200L) {
                    synchronized (watchSignal) {
                        watchSignal.wait(1500L);
                    }
                    continue;
                }

                JSONObject data = apiClient.fetchMessagesJson(cid);
                if (data != null && cid.equals(activeConvId) && voiceModeEnabled) {
                    JSONArray msgs = data.optJSONArray("messages");
                    if (msgs != null && msgs.length() > 0) {
                        int startIdx = Math.max(0, msgs.length() - 6);
                        for (int i = startIdx; i < msgs.length(); i++) {
                            JSONObject m = msgs.optJSONObject(i);
                            if (m == null) continue;
                            if (!"agent".equals(m.optString("sender_type", ""))) continue;
                            String mid = m.optString("id", "");
                            String st = m.optString("status", "done");
                            String body = m.optString("content", "");
                            if (!mid.isEmpty()) {
                                onMessageSnapshot(cid, mid, st, body);
                            }
                        }
                    }
                    JSONObject convObj = data.optJSONObject("conversation");
                    boolean busy = convObj != null && convObj.optBoolean("busy", false);
                    if (!busy && (receivedAgentForPendingTurn || (System.currentTimeMillis() - turnDispatchedMs > 12000L))) {
                        awaitingReplyUntilMs = 0L;
                    }
                }

                synchronized (watchSignal) {
                    watchSignal.wait(1800L);
                }
            } catch (InterruptedException ie) {
                if (destroyed.get()) break;
            } catch (Exception ignored) {
            }
        }
    }

    // ------------------------------------------------------------------
    // Stage 1: Prefetch synthesizer (PC edge-tts primary, fallback flag)
    // ------------------------------------------------------------------
    private void synthLoop() {
        while (!destroyed.get()) {
            try {
                SpeechJob job = synthQueue.take();
                if (destroyed.get()) break;
                if (job.epoch != playbackEpoch.get()) continue;

                File mp3File = null;
                if (!"local".equals(enginePref)) {
                    byte[] audio = apiClient.fetchTtsAudio(job.text, voiceName, rateStr);
                    if (audio != null && audio.length > 256 && job.epoch == playbackEpoch.get()) {
                        mp3File = writeTempMp3(audio);
                    }
                }
                if (job.epoch != playbackEpoch.get()) {
                    deleteQuietly(mp3File);
                    continue;
                }
                playQueue.put(new PreparedAudio(job, mp3File));
            } catch (InterruptedException ie) {
                if (destroyed.get()) break;
            } catch (Exception ignored) {
            }
        }
    }

    private File writeTempMp3(byte[] data) {
        try {
            if (!ttsCacheDir.exists()) ttsCacheDir.mkdirs();
            File f = new File(ttsCacheDir, "seg_" + fileSeq.incrementAndGet() + ".mp3");
            try (FileOutputStream fos = new FileOutputStream(f)) {
                fos.write(data);
            }
            return f;
        } catch (Exception e) {
            return null;
        }
    }

    // ------------------------------------------------------------------
    // Stage 2: Audio player (MediaPlayer for edge-tts + local TTS fallback)
    // ------------------------------------------------------------------
    private void playLoop() {
        while (!destroyed.get()) {
            try {
                PreparedAudio item = playQueue.take();
                if (destroyed.get()) {
                    deleteQuietly(item.mp3File);
                    break;
                }
                if (item.job.epoch != playbackEpoch.get()) {
                    deleteQuietly(item.mp3File);
                    continue;
                }

                requestAudioFocus();
                speaking = true;
                speakingMsgId = item.job.msgId;
                activeEngineUsed = item.mp3File != null ? "edge" : "local";
                if (voiceModeEnabled) {
                    VoiceKeepAliveService.startOrUpdate(
                            ctx,
                            item.mp3File != null ? "正在播报（电脑拟人语音）…" : "正在播报（手机本地语音）…",
                            true
                    );
                }
                notifyStateChanged();

                boolean playedOk = false;
                if (item.mp3File != null) {
                    playedOk = playMp3Blocking(item.mp3File, item.job.epoch);
                    deleteQuietly(item.mp3File);
                }
                if (!playedOk && item.job.epoch == playbackEpoch.get() && !destroyed.get()) {
                    activeEngineUsed = "local";
                    notifyStateChanged();
                    playLocalTtsBlocking(item.job.text, item.job.epoch);
                }

                if (playQueue.isEmpty() && synthQueue.isEmpty()) {
                    speaking = false;
                    speakingMsgId = "";
                    activeEngineUsed = "";
                    abandonAudioFocus();
                    if (voiceModeEnabled && VoiceKeepAliveService.isRunning()) {
                        VoiceKeepAliveService.startOrUpdate(ctx, "朗读模式已开启 · 等待 AI 回复…", false);
                    }
                    notifyStateChanged();
                }
            } catch (InterruptedException ie) {
                if (destroyed.get()) break;
            } catch (Exception ignored) {
            }
        }
    }

    private boolean playMp3Blocking(File file, int epoch) {
        if (file == null || !file.isFile() || epoch != playbackEpoch.get()) return false;
        CountDownLatch latch = new CountDownLatch(1);
        final AtomicBoolean ok = new AtomicBoolean(false);
        MediaPlayer mp = new MediaPlayer();
        try {
            AudioAttributes attrs = new AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build();
            mp.setAudioAttributes(attrs);
            mp.setDataSource(file.getAbsolutePath());
            mp.setOnCompletionListener(player -> {
                ok.set(true);
                latch.countDown();
            });
            mp.setOnErrorListener((player, what, extra) -> {
                ok.set(false);
                latch.countDown();
                return true;
            });
            mp.prepare();

            synchronized (mediaLock) {
                if (epoch != playbackEpoch.get() || destroyed.get()) {
                    mp.release();
                    return true;
                }
                activePlayer = mp;
                activePlayLatch = latch;
                mp.start();
            }
            latch.await(90, TimeUnit.SECONDS);
            return ok.get() || epoch != playbackEpoch.get();
        } catch (Exception e) {
            return false;
        } finally {
            synchronized (mediaLock) {
                if (activePlayer == mp) activePlayer = null;
                if (activePlayLatch == latch) activePlayLatch = null;
            }
            try {
                if (mp.isPlaying()) mp.stop();
            } catch (Exception ignored) {
            }
            try {
                mp.release();
            } catch (Exception ignored) {
            }
        }
    }

    private boolean ensureLocalTtsReady() {
        if (localTtsReady && localTts != null) return true;
        CountDownLatch initLatch;
        synchronized (ttsLock) {
            if (localTtsReady && localTts != null) return true;
            if (localTts == null) {
                localTtsInitLatch = new CountDownLatch(1);
                final CountDownLatch curLatch = localTtsInitLatch;
                try {
                    localTts = new TextToSpeech(ctx, status -> {
                        if (status == TextToSpeech.SUCCESS && localTts != null) {
                            try {
                                localTts.setLanguage(Locale.CHINA);
                                AudioAttributes attrs = new AudioAttributes.Builder()
                                        .setUsage(AudioAttributes.USAGE_MEDIA)
                                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                                        .build();
                                localTts.setAudioAttributes(attrs);
                                localTts.setOnUtteranceProgressListener(new UtteranceProgressListener() {
                                    @Override
                                    public void onStart(String utteranceId) {
                                    }

                                    @Override
                                    public void onDone(String utteranceId) {
                                        releaseTtsLatchIfMatch(utteranceId);
                                    }

                                    @Override
                                    public void onError(String utteranceId) {
                                        releaseTtsLatchIfMatch(utteranceId);
                                    }
                                });
                                localTtsReady = true;
                            } catch (Exception ignored) {
                            }
                        }
                        curLatch.countDown();
                    });
                } catch (Exception e) {
                    curLatch.countDown();
                }
            }
            initLatch = localTtsInitLatch;
        }
        if (initLatch != null) {
            try {
                initLatch.await(4, TimeUnit.SECONDS);
            } catch (InterruptedException ignored) {
            }
        }
        return localTtsReady && localTts != null;
    }

    private void releaseTtsLatchIfMatch(String utteranceId) {
        synchronized (ttsLock) {
            if (utteranceId != null && utteranceId.equals(localTtsUtteranceId)) {
                CountDownLatch l = localTtsPlayLatch;
                localTtsPlayLatch = null;
                if (l != null) l.countDown();
            }
        }
    }

    private void playLocalTtsBlocking(String text, int epoch) {
        if (epoch != playbackEpoch.get() || !ensureLocalTtsReady()) return;
        CountDownLatch latch = new CountDownLatch(1);
        String uid = "u_" + fileSeq.incrementAndGet();
        synchronized (ttsLock) {
            if (epoch != playbackEpoch.get() || localTts == null) return;
            localTtsUtteranceId = uid;
            localTtsPlayLatch = latch;
            try {
                localTts.setSpeechRate(rateStringToFloat(rateStr));
                Bundle params = new Bundle();
                params.putInt(TextToSpeech.Engine.KEY_PARAM_STREAM, AudioManager.STREAM_MUSIC);
                int r = localTts.speak(text, TextToSpeech.QUEUE_FLUSH, params, uid);
                if (r != TextToSpeech.SUCCESS) {
                    localTtsPlayLatch = null;
                    return;
                }
            } catch (Exception e) {
                localTtsPlayLatch = null;
                return;
            }
        }
        try {
            latch.await(60, TimeUnit.SECONDS);
        } catch (InterruptedException ignored) {
        }
    }

    private static float rateStringToFloat(String rate) {
        if (rate == null || rate.isEmpty()) return 1.05f;
        try {
            String s = rate.trim();
            if (s.endsWith("%")) {
                int pct = Integer.parseInt(s.substring(0, s.length() - 1).replace("+", ""));
                float f = 1.0f + pct / 100.0f;
                return Math.max(0.6f, Math.min(2.0f, f));
            }
            float f = Float.parseFloat(s.replace("x", "").replace("X", ""));
            return Math.max(0.6f, Math.min(2.0f, f));
        } catch (Exception ignored) {
            return 1.05f;
        }
    }

    private void requestAudioFocus() {
        if (audioManager == null || hasAudioFocus) return;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                AudioAttributes attrs = new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                        .build();
                audioFocusRequest = new AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
                        .setAudioAttributes(attrs)
                        .setOnAudioFocusChangeListener(focusChange -> {
                            if (focusChange == AudioManager.AUDIOFOCUS_LOSS) {
                                stopPlayback();
                            }
                        })
                        .build();
                audioManager.requestAudioFocus(audioFocusRequest);
            } else {
                audioManager.requestAudioFocus(
                        null,
                        AudioManager.STREAM_MUSIC,
                        AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK
                );
            }
            hasAudioFocus = true;
        } catch (Exception ignored) {
        }
    }

    private void abandonAudioFocus() {
        if (audioManager == null || !hasAudioFocus) return;
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && audioFocusRequest != null) {
                audioManager.abandonAudioFocusRequest(audioFocusRequest);
            } else {
                audioManager.abandonAudioFocus(null);
            }
        } catch (Exception ignored) {
        }
        hasAudioFocus = false;
    }

    private void notifyStateChanged() {
        if (stateListener != null) {
            try {
                stateListener.onVoiceStateChanged(getStateJson());
            } catch (Exception ignored) {
            }
        }
    }

    private void cleanupTempFiles() {
        try {
            File[] files = ttsCacheDir.listFiles();
            if (files != null) {
                for (File f : files) deleteQuietly(f);
            }
        } catch (Exception ignored) {
        }
    }

    private static void deleteQuietly(File f) {
        if (f != null) {
            try {
                f.delete();
            } catch (Exception ignored) {
            }
        }
    }

    public void destroy() {
        destroyed.set(true);
        awaitingReplyUntilMs = 0L;
        stopPlayback();
        VoiceKeepAliveService.setControlCallback(null);
        VoiceKeepAliveService.stopService(ctx);
        if (noisyRegistered) {
            try {
                ctx.unregisterReceiver(noisyReceiver);
            } catch (Exception ignored) {
            }
            noisyRegistered = false;
        }
        synchronized (watchSignal) {
            watchSignal.notifyAll();
        }
        watchThread.interrupt();
        synthThread.interrupt();
        playThread.interrupt();
        synchronized (ttsLock) {
            if (localTts != null) {
                try {
                    localTts.shutdown();
                } catch (Exception ignored) {
                }
                localTts = null;
                localTtsReady = false;
            }
        }
        cleanupTempFiles();
    }
}
