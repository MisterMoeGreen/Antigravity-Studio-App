package ai.agy.app

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.*
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.concurrent.ConcurrentHashMap

object AgyNotificationManager {
    const val TAG = "AgyNotifMgr"

    const val CHANNEL_ID_COMPLETION = "agy_completion_v2"
    const val CHANNEL_ID_PROGRESS = "agy_progress_channel_v2"

    const val NOTIF_ID_COMPLETION = 3001
    const val NOTIF_ID_BG_TASK_COMPLETION = 3002
    const val NOTIF_ID_PERMISSION = 3003
    const val NOTIF_ID_LIVE_PROGRESS = 4001

    const val ACTION_OPEN_SESSION = "ai.agy.app.action.OPEN_SESSION"
    const val ACTION_HIDE_LIVE_NOTIFICATION = "ai.agy.app.action.HIDE_LIVE_NOTIFICATION"
    const val ACTION_DISMISS_LIVE_NOTIFICATION = "ai.agy.app.action.DISMISS_LIVE_NOTIFICATION"
    const val ACTION_STOP_AGENT = "ai.agy.app.action.STOP_AGENT"
    const val EXTRA_CONVERSATION_ID = "extra_conversation_id"

    private const val MIN_STATE_UPDATE_INTERVAL_MS = 250L
    private const val MIN_TIMER_UPDATE_INTERVAL_MS = 1000L

    private val RE_CODE_FENCE_BLOCK = Regex("```[\\s\\S]*?```")
    private val RE_CODE_FENCE_UNCLOSED = Regex("```[\\s\\S]*$")
    private val RE_MARKDOWN_IMAGE = Regex("!\\[[^\\]]*]\\([^)]*\\)")
    private val RE_MARKDOWN_LINK = Regex("\\[([^\\]]+)]\\([^)]*\\)")
    private val RE_INLINE_CODE = Regex("`([^`]+)`")
    private val RE_HEADERS = Regex("(?m)^#{1,6}\\s+")
    private val RE_BLOCKQUOTES = Regex("(?m)^>\\s?")
    private val RE_EMPHASIS = Regex("(\\*\\*|__|\\*|_|~~)")
    private val RE_MULTI_WHITESPACE = Regex("\\s+")

    data class SessionLiveState(
        val conversationId: String,
        var sessionTitle: String = "Active Session",
        var statusText: String = "Thinking...",
        var startElapsedRealtimeMs: Long = SystemClock.elapsedRealtime(),
        var elapsedSeconds: Double = 0.0,
        var lastToolCall: String = "",
        var totalToolCalls: Int = 0,
        var isRunning: Boolean = false,
        var isPinned: Boolean = false,
        var abortedByUser: Boolean = false,
        var lastNotifiedAtMs: Long = 0L,
        var lastCompletionNotifiedAtMs: Long = 0L,
        var lastBgTaskCompletionNotifiedAtMs: Long = 0L,
        var lastSignature: String = ""
    )

    private val sessionStates = ConcurrentHashMap<String, SessionLiveState>()
    private val stateLock = Any()
    private val managerScope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private var tickerJob: Job? = null

    @Volatile var isAppForeground: Boolean = false
    @Volatile var activeConversationId: String? = null
    @Volatile var pendingDeepLinkConversationId: String? = null

    fun initChannels(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(NotificationManager::class.java) ?: return

            try {
                nm.deleteNotificationChannel("agy_completion_channel")
            } catch (_: Exception) {}

            val compChannel = NotificationChannel(
                CHANNEL_ID_COMPLETION,
                "Agent & Task Completions",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "High-priority heads-up alerts when an agent finishes a turn or a background task completes"
                enableLights(true)
                lightColor = Color.rgb(0, 163, 255)
                enableVibration(true)
                lockscreenVisibility = android.app.Notification.VISIBILITY_PUBLIC
                setShowBadge(true)
            }
            nm.createNotificationChannel(compChannel)

            try {
                nm.deleteNotificationChannel("agy_progress_channel")
            } catch (_: Exception) {}

            val progChannel = NotificationChannel(
                CHANNEL_ID_PROGRESS,
                "Agent Live Progress",
                NotificationManager.IMPORTANCE_DEFAULT
            ).apply {
                description = "Prominent live execution status, elapsed time, and tool calls for pinned sessions"
                enableLights(false)
                enableVibration(true)
                setShowBadge(false)
            }
            nm.createNotificationChannel(progChannel)
        }
    }

    fun hasNotificationPermission(context: Context): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            true
        }
    }

    fun resolveCanonicalCidLocked(cid: String): String {
        val trimmed = cid.trim()
        if (trimmed.isEmpty()) return trimmed
        if (sessionStates.containsKey(trimmed)) return trimmed
        val lower = trimmed.lowercase()
        for (existingKey in sessionStates.keys) {
            val existingLower = existingKey.lowercase()
            if (existingLower == lower) return existingKey
            val minLen = minOf(existingLower.length, lower.length)
            if (minLen >= 6 && (existingLower.startsWith(lower) || lower.startsWith(existingLower))) {
                return existingKey
            }
        }
        return trimmed
    }

    fun onActiveSessionChanged(context: Context, conversationId: String?) {
        val normalized = conversationId?.trim()?.ifEmpty { null }
        activeConversationId = normalized
        if (normalized != null && isAppForeground) {
            clearCompletionNotification(context, normalized)
        }
    }

    fun isPinned(conversationId: String): Boolean {
        synchronized(stateLock) {
            return sessionStates[conversationId]?.let { it.isRunning && it.isPinned } == true
        }
    }

    fun pinSession(
        context: Context,
        conversationId: String,
        sessionTitle: String,
        initialStatus: String
    ): Boolean {
        if (!hasNotificationPermission(context)) {
            return false
        }
        synchronized(stateLock) {
            val state = sessionStates.getOrPut(conversationId) {
                SessionLiveState(conversationId = conversationId)
            }
            state.isRunning = true
            state.isPinned = true
            state.abortedByUser = false
            if (sessionTitle.isNotBlank()) state.sessionTitle = sessionTitle
            if (initialStatus.isNotBlank()) state.statusText = initialStatus
            val nowRealtime = SystemClock.elapsedRealtime()
            if (state.startElapsedRealtimeMs <= 0L) {
                state.startElapsedRealtimeMs = nowRealtime
            }
            state.elapsedSeconds = ((nowRealtime - state.startElapsedRealtimeMs).coerceAtLeast(0L)) / 1000.0
            dispatchLiveNotificationLocked(context, state, force = true)
            ensureTickerRunning(context.applicationContext)
        }
        return true
    }

    fun unpinSession(context: Context, conversationId: String) {
        synchronized(stateLock) {
            sessionStates[conversationId]?.let {
                it.isPinned = false
                it.lastSignature = ""
            }
            val nm = context.getSystemService(NotificationManager::class.java)
            nm?.cancel(conversationId, NOTIF_ID_LIVE_PROGRESS)
        }
    }

    fun clearLiveProgressNotification(context: Context, conversationId: String) {
        synchronized(stateLock) {
            sessionStates[conversationId]?.let {
                it.isRunning = false
                it.isPinned = false
                it.lastSignature = ""
            }
            val nm = context.getSystemService(NotificationManager::class.java)
            nm?.cancel(conversationId, NOTIF_ID_LIVE_PROGRESS)
        }
    }

    fun clearCompletionNotification(context: Context, conversationId: String) {
        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        val canonicalCid = synchronized(stateLock) { resolveCanonicalCidLocked(conversationId) }
        nm.cancel(canonicalCid, NOTIF_ID_COMPLETION)
        nm.cancel(canonicalCid, NOTIF_ID_BG_TASK_COMPLETION)
        if (canonicalCid != conversationId) {
            nm.cancel(conversationId, NOTIF_ID_COMPLETION)
            nm.cancel(conversationId, NOTIF_ID_BG_TASK_COMPLETION)
        }
    }

    fun migrateSession(context: Context, oldConversationId: String, newConversationId: String) {
        val oldCid = oldConversationId.trim()
        val newCid = newConversationId.trim()
        if (oldCid.isEmpty() || newCid.isEmpty() || oldCid == newCid) return

        synchronized(stateLock) {
            Log.i(TAG, "Migrating notification session $oldCid -> $newCid")
            val oldState = sessionStates.remove(oldCid)
            val nm = context.getSystemService(NotificationManager::class.java)
            nm?.cancel(oldCid, NOTIF_ID_LIVE_PROGRESS)
            nm?.cancel(oldCid, NOTIF_ID_COMPLETION)

            if (activeConversationId.isNullOrBlank() || activeConversationId == oldCid || activeConversationId == "default" || oldCid.isBlank()) {
                activeConversationId = newCid
            }
            if (pendingDeepLinkConversationId == oldCid) {
                pendingDeepLinkConversationId = newCid
            }

            if (oldState != null) {
                val newState = oldState.copy(conversationId = newCid)
                newState.lastSignature = ""
                sessionStates[newCid] = newState
                if (newState.isRunning && newState.isPinned) {
                    dispatchLiveNotificationLocked(context, newState, force = true)
                    ensureTickerRunning(context.applicationContext)
                }
            }
        }
    }

    fun updateLiveProgress(
        context: Context,
        conversationId: String,
        sessionTitle: String,
        statusText: String,
        elapsedSeconds: Double,
        lastToolCall: String,
        totalToolCalls: Int
    ) {
        synchronized(stateLock) {
            val state = sessionStates.getOrPut(conversationId) {
                SessionLiveState(conversationId = conversationId)
            }
            state.isRunning = true
            if (sessionTitle.isNotBlank()) state.sessionTitle = sessionTitle
            if (statusText.isNotBlank()) state.statusText = statusText
            if (elapsedSeconds > 0.0) {
                state.elapsedSeconds = elapsedSeconds
                state.startElapsedRealtimeMs =
                    SystemClock.elapsedRealtime() - (elapsedSeconds * 1000.0).toLong()
            }
            if (lastToolCall.isNotBlank()) state.lastToolCall = lastToolCall
            if (totalToolCalls >= 0) state.totalToolCalls = totalToolCalls

            if (!state.isPinned) return
            dispatchLiveNotificationLocked(context, state, force = false)
        }
    }

    private fun ensureTickerRunning(appContext: Context) {
        if (tickerJob?.isActive == true) return
        tickerJob = managerScope.launch {
            while (isActive) {
                delay(1000L)
                var anyPinned = false
                synchronized(stateLock) {
                    val nowRealtime = SystemClock.elapsedRealtime()
                    for (state in sessionStates.values) {
                        if (state.isRunning && state.isPinned) {
                            anyPinned = true
                            state.elapsedSeconds =
                                ((nowRealtime - state.startElapsedRealtimeMs).coerceAtLeast(0L)) / 1000.0
                            dispatchLiveNotificationLocked(appContext, state, force = false)
                        }
                    }
                    if (!anyPinned) {
                        tickerJob = null
                    }
                }
                if (!anyPinned) break
            }
        }
    }

    private fun dispatchLiveNotificationLocked(
        context: Context,
        state: SessionLiveState,
        force: Boolean
    ) {
        if (!state.isRunning || !state.isPinned || !hasNotificationPermission(context)) return

        val now = SystemClock.elapsedRealtime()
        val stateSignature = "${state.sessionTitle}|${state.statusText}|${state.lastToolCall}|${state.totalToolCalls}"
        val stateChanged = stateSignature != state.lastSignature
        val elapsedSinceLastNotif = now - state.lastNotifiedAtMs

        if (!force) {
            if (stateChanged && elapsedSinceLastNotif < MIN_STATE_UPDATE_INTERVAL_MS) {
                return
            }
            if (!stateChanged && elapsedSinceLastNotif < MIN_TIMER_UPDATE_INTERVAL_MS) {
                return
            }
        }

        state.lastSignature = stateSignature
        state.lastNotifiedAtMs = now

        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        val cid = state.conversationId
        val displayTitle = state.sessionTitle.trim().ifEmpty { "Active Session" }
        val totalSecs = state.elapsedSeconds.toInt().coerceAtLeast(0)
        val formattedTime = if (totalSecs < 60) {
            "${totalSecs}s"
        } else {
            "${totalSecs / 60}m ${totalSecs % 60}s"
        }

        val contentLine = if (state.lastToolCall.isNotBlank()) {
            "${state.statusText} ($formattedTime) • ${state.lastToolCall}"
        } else {
            "${state.statusText} ($formattedTime)"
        }

        val bigTextContent = buildString {
            append("• Status: ").append(state.statusText).append("\n")
            append("• Elapsed: ").append(formattedTime).append("\n")
            if (state.lastToolCall.isNotBlank()) {
                append("• Last Tool: ").append(state.lastToolCall).append("\n")
            }
            append("• Tool Calls: ").append(state.totalToolCalls)
        }

        val pendingFlags = PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT

        val openIntent = Intent(context, MainActivity::class.java).apply {
            action = ACTION_OPEN_SESSION
            data = Uri.parse("agy://notif/open/${Uri.encode(cid)}")
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_CONVERSATION_ID, cid)
        }
        val openReqCode = (cid.hashCode() and 0x0FFFFFFF) or 0x20000000
        val openPendingIntent = PendingIntent.getActivity(context, openReqCode, openIntent, pendingFlags)

        val hideIntent = Intent(context, NotificationActionReceiver::class.java).apply {
            action = ACTION_HIDE_LIVE_NOTIFICATION
            data = Uri.parse("agy://notif/hide/${Uri.encode(cid)}")
            putExtra(EXTRA_CONVERSATION_ID, cid)
        }
        val hideReqCode = (cid.hashCode() and 0x0FFFFFFF) or 0x30000000
        val hidePendingIntent = PendingIntent.getBroadcast(context, hideReqCode, hideIntent, pendingFlags)

        val dismissIntent = Intent(context, NotificationActionReceiver::class.java).apply {
            action = ACTION_DISMISS_LIVE_NOTIFICATION
            data = Uri.parse("agy://notif/dismiss/${Uri.encode(cid)}")
            putExtra(EXTRA_CONVERSATION_ID, cid)
        }
        val dismissReqCode = (cid.hashCode() and 0x0FFFFFFF) or 0x40000000
        val dismissPendingIntent = PendingIntent.getBroadcast(context, dismissReqCode, dismissIntent, pendingFlags)

        val stopIntent = Intent(context, NotificationActionReceiver::class.java).apply {
            action = ACTION_STOP_AGENT
            data = Uri.parse("agy://notif/stop/${Uri.encode(cid)}")
            putExtra(EXTRA_CONVERSATION_ID, cid)
        }
        val stopReqCode = (cid.hashCode() and 0x0FFFFFFF) or 0x50000000
        val stopPendingIntent = PendingIntent.getBroadcast(context, stopReqCode, stopIntent, pendingFlags)

        val notification = NotificationCompat.Builder(context, CHANNEL_ID_PROGRESS)
            .setSmallIcon(R.drawable.ic_stat_antigravity)
            .setColor(ContextCompat.getColor(context, R.color.brand_primary))
            .setContentTitle("$displayTitle • Running")
            .setContentText(contentLine)
            .setStyle(
                NotificationCompat.BigTextStyle()
                    .setBigContentTitle("$displayTitle • Live Progress")
                    .setSummaryText(formattedTime)
                    .bigText(bigTextContent)
            )
            .setContentIntent(openPendingIntent)
            .setDeleteIntent(dismissPendingIntent)
            .addAction(
                NotificationCompat.Action.Builder(
                    android.R.drawable.ic_menu_close_clear_cancel,
                    "Hide",
                    hidePendingIntent
                ).build()
            )
            .addAction(
                NotificationCompat.Action.Builder(
                    android.R.drawable.ic_delete,
                    "Stop",
                    stopPendingIntent
                ).build()
            )
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_DEFAULT)
            .setCategory(NotificationCompat.CATEGORY_PROGRESS)
            .build()

        try {
            nm.notify(cid, NOTIF_ID_LIVE_PROGRESS, notification)
        } catch (e: SecurityException) {
            Log.w(TAG, "POST_NOTIFICATIONS not granted: ${e.message}")
        }
    }

    fun shouldSendCompletionNotification(conversationId: String, isBackgroundTask: Boolean = false): Boolean {
        // When app is in background, screen off, or closed: ALWAYS notify.
        if (!isAppForeground) return true

        // When app is in foreground: suppress notification only if the user is actively
        // viewing this exact session, because they are already watching the result in real time.
        val active = activeConversationId?.trim()?.lowercase() ?: return true
        val target = conversationId.trim().lowercase()
        if (active == target) return false

        val minLen = minOf(active.length, target.length)
        if (minLen >= 6 && (active.startsWith(target) || target.startsWith(active))) {
            return false
        }

        // User is in the app, but looking at a different session -> notify so they know this task/turn finished.
        return true
    }

    fun postCompletionNotification(
        context: Context,
        conversationId: String,
        sessionTitle: String,
        rawPreview: String,
        turnStatus: String = "COMPLETED",
        isBackgroundTask: Boolean = false
    ) {
        val canonicalCid: String
        val wasAbortedByUser: Boolean
        val isDuplicateCompletion: Boolean
        val now = SystemClock.elapsedRealtime()

        synchronized(stateLock) {
            canonicalCid = resolveCanonicalCidLocked(conversationId)
            val state = sessionStates.getOrPut(canonicalCid) { SessionLiveState(canonicalCid) }
            wasAbortedByUser = state.abortedByUser

            if (isBackgroundTask) {
                isDuplicateCompletion = (now - state.lastBgTaskCompletionNotifiedAtMs) < 2500L
                if (!isDuplicateCompletion) {
                    state.lastBgTaskCompletionNotifiedAtMs = now
                }
            } else {
                isDuplicateCompletion = (now - state.lastCompletionNotifiedAtMs) < 2500L
                if (!isDuplicateCompletion) {
                    state.lastCompletionNotifiedAtMs = now
                }
                state.isRunning = false
                state.isPinned = false
                state.lastSignature = ""
                val nm = context.getSystemService(NotificationManager::class.java)
                nm?.cancel(canonicalCid, NOTIF_ID_LIVE_PROGRESS)
            }
            Unit
        }

        if (wasAbortedByUser || isDuplicateCompletion || turnStatus.equals("INTERRUPTED", ignoreCase = true)) {
            return
        }

        if (!shouldSendCompletionNotification(canonicalCid, isBackgroundTask) || !hasNotificationPermission(context)) {
            return
        }

        val nm = context.getSystemService(NotificationManager::class.java) ?: return
        val cleanPreview = sanitizeMarkdownPreview(rawPreview)
        val displayTitle = sessionTitle.trim().ifEmpty { "Session ${canonicalCid.take(6)}" }
        val statusHeading = if (isBackgroundTask) {
            if (turnStatus.equals("ERROR", ignoreCase = true)) "Background task failed" else "Background task finished"
        } else {
            if (turnStatus.equals("ERROR", ignoreCase = true)) "Agent encountered an error" else "Agent finished"
        }

        val clickIntent = Intent(context, MainActivity::class.java).apply {
            action = ACTION_OPEN_SESSION
            data = Uri.parse("agy://notif/complete/${Uri.encode(canonicalCid)}")
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra(EXTRA_CONVERSATION_ID, canonicalCid)
        }
        val notifId = if (isBackgroundTask) NOTIF_ID_BG_TASK_COMPLETION else NOTIF_ID_COMPLETION
        val compReqCode = (canonicalCid.hashCode() and 0x0FFFFFFF) or (if (isBackgroundTask) 0x60000000 else 0x10000000)
        val contentPendingIntent = PendingIntent.getActivity(
            context,
            compReqCode,
            clickIntent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        val bodyText = cleanPreview.ifEmpty {
            if (turnStatus.equals("ERROR", ignoreCase = true)) {
                if (isBackgroundTask) "Background task terminated with an error." else "Turn terminated with an error."
            } else {
                if (isBackgroundTask) "Background task completed successfully." else "Turn execution completed."
            }
        }

        val notification = NotificationCompat.Builder(context, CHANNEL_ID_COMPLETION)
            .setSmallIcon(R.drawable.ic_stat_antigravity)
            .setColor(ContextCompat.getColor(context, R.color.brand_primary))
            .setContentTitle(displayTitle)
            .setContentText("$statusHeading • $bodyText")
            .setStyle(
                NotificationCompat.BigTextStyle()
                    .setBigContentTitle(displayTitle)
                    .setSummaryText(statusHeading)
                    .bigText(bodyText)
            )
            .setContentIntent(contentPendingIntent)
            .setAutoCancel(true)
            .setOnlyAlertOnce(false)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setDefaults(NotificationCompat.DEFAULT_ALL)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .build()

        try {
            nm.notify(canonicalCid, notifId, notification)
        } catch (e: SecurityException) {
            Log.w(TAG, "POST_NOTIFICATIONS not granted: ${e.message}")
        }
    }

    fun handleDaemonEvent(context: Context, jsonPayload: String) {
        try {
            val obj = JSONObject(jsonPayload)
            val event = obj.optString("event", "")
            val cid = obj.optString("conversation_id", "").trim()
            if (cid.isEmpty()) return

            when (event) {
                "turn_start" -> {
                    synchronized(stateLock) {
                        val canonicalCid = resolveCanonicalCidLocked(cid)
                        val state = sessionStates.getOrPut(canonicalCid) { SessionLiveState(canonicalCid) }
                        state.isRunning = true
                        state.abortedByUser = false
                        state.startElapsedRealtimeMs = SystemClock.elapsedRealtime()
                        state.elapsedSeconds = 0.0
                        state.totalToolCalls = 0
                        state.lastToolCall = ""
                        state.statusText = obj.optString("status", "Thinking...")
                        val title = obj.optString("title", "")
                        if (title.isNotBlank()) state.sessionTitle = title
                    }
                }
                "live_progress" -> {
                    updateLiveProgress(
                        context = context,
                        conversationId = cid,
                        sessionTitle = obj.optString("title", ""),
                        statusText = obj.optString("status", ""),
                        elapsedSeconds = obj.optDouble("elapsed", -1.0),
                        lastToolCall = obj.optString("last_tool", ""),
                        totalToolCalls = obj.optInt("tool_count", -1)
                    )
                }
                "conversation_assigned" -> {
                    val oldCid = obj.optString("old_conversation_id", "").trim()
                    val newCid = obj.optString("conversation_id", "").trim()
                    migrateSession(context, oldCid, newCid)
                }
                "turn_complete", "task_completed" -> {
                    val isBackgroundTask = (event == "task_completed")
                    val summary = obj.optString("title", if (isBackgroundTask) "Background task finished" else "")
                    val status = obj.optString("status", "COMPLETED")
                    val preview = obj.optString("preview", "")
                    val finalPreview = if (preview.isNotBlank()) preview else status
                    val exitCode = obj.optInt("exit_code", 0)
                    postCompletionNotification(
                        context = context,
                        conversationId = cid,
                        sessionTitle = summary,
                        rawPreview = finalPreview,
                        turnStatus = if (exitCode == 0 && !status.equals("ERROR", ignoreCase = true)) "COMPLETED" else "ERROR",
                        isBackgroundTask = isBackgroundTask
                    )
                }
                "permission_request" -> {
                    if (!hasNotificationPermission(context)) return
                    val nm = context.getSystemService(NotificationManager::class.java) ?: return
                    val title = obj.optString("title", "Approval needed").trim().ifEmpty { "Approval needed" }
                    val preview = sanitizeMarkdownPreview(obj.optString("preview", "Action requires your confirmation."))
                        .ifEmpty { "Action requires your confirmation." }
                    val clickIntent = Intent(context, MainActivity::class.java).apply {
                        action = ACTION_OPEN_SESSION
                        data = Uri.parse("agy://notif/permission/${Uri.encode(cid)}")
                        flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                        putExtra(EXTRA_CONVERSATION_ID, cid)
                    }
                    val reqCode = (cid.hashCode() and 0x0FFFFFFF) or 0x70000000
                    val contentPendingIntent = PendingIntent.getActivity(
                        context,
                        reqCode,
                        clickIntent,
                        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
                    )
                    val notification = NotificationCompat.Builder(context, CHANNEL_ID_COMPLETION)
                        .setSmallIcon(R.drawable.ic_stat_antigravity)
                        .setColor(ContextCompat.getColor(context, R.color.brand_primary))
                        .setContentTitle(title)
                        .setContentText(preview)
                        .setStyle(NotificationCompat.BigTextStyle().bigText(preview))
                        .setContentIntent(contentPendingIntent)
                        .setAutoCancel(true)
                        .setPriority(NotificationCompat.PRIORITY_HIGH)
                        .setDefaults(NotificationCompat.DEFAULT_ALL)
                        .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                        .setCategory(NotificationCompat.CATEGORY_MESSAGE)
                        .build()
                    try {
                        nm.notify(cid, NOTIF_ID_PERMISSION, notification)
                    } catch (e: SecurityException) {
                        Log.w(TAG, "POST_NOTIFICATIONS not granted: ${e.message}")
                    }
                }
                "permission_dismissed" -> {
                    val nm = context.getSystemService(NotificationManager::class.java)
                    nm?.cancel(cid, NOTIF_ID_PERMISSION)
                }
            }
        } catch (e: Exception) {
            Log.w(TAG, "Malformed daemon notification payload: ${e.message}")
        }
    }

    fun requestSessionAbort(
        context: Context,
        conversationId: String,
        onComplete: (() -> Unit)? = null
    ) {
        synchronized(stateLock) {
            val state = sessionStates.getOrPut(conversationId) {
                SessionLiveState(conversationId = conversationId)
            }
            state.abortedByUser = true
            state.isRunning = false
            state.isPinned = false
            val nm = context.getSystemService(NotificationManager::class.java)
            nm?.cancel(conversationId, NOTIF_ID_LIVE_PROGRESS)
        }

        managerScope.launch(Dispatchers.IO) {
            try {
                val port = AgyForegroundService.readyPortFlow.value ?: 8081
                val token = AgyForegroundService.authTokenFlow.value ?: ""
                val encodedCid = URLEncoder.encode(conversationId, "UTF-8")
                val url = URL("http://127.0.0.1:$port/api/session/abort?cid=$encodedCid")
                val conn = (url.openConnection() as HttpURLConnection).apply {
                    requestMethod = "GET"
                    connectTimeout = 4000
                    readTimeout = 4000
                    setRequestProperty("X-Auth-Token", token)
                }
                val code = conn.responseCode
                Log.i(TAG, "Native abort GET /api/session/abort returned HTTP $code for $conversationId")
                conn.disconnect()
            } catch (e: Exception) {
                Log.w(TAG, "Direct HTTP abort failed, falling back to UI bridge: ${e.message}")
            } finally {
                MainActivity.notifySessionAbort(conversationId)
                onComplete?.invoke()
            }
        }
    }

    fun sanitizeMarkdownPreview(markdown: String): String {
        if (markdown.isBlank()) return ""
        var text = markdown.take(2000).trim()
        text = text.replace(RE_CODE_FENCE_BLOCK, " [code] ")
        text = text.replace(RE_CODE_FENCE_UNCLOSED, " [code] ")
        text = text.replace(RE_MARKDOWN_IMAGE, "")
        text = text.replace(RE_MARKDOWN_LINK, "$1")
        text = text.replace(RE_INLINE_CODE, "$1")
        text = text.replace(RE_HEADERS, "")
        text = text.replace(RE_BLOCKQUOTES, "")
        text = text.replace(RE_EMPHASIS, "")
        text = text.replace(RE_MULTI_WHITESPACE, " ").trim()
        if (text.length > 180) {
            val sub = text.substring(0, 180)
            val lastSpace = sub.lastIndexOf(' ')
            text = if (lastSpace > 130) "${sub.substring(0, lastSpace)}…" else "$sub…"
        }
        return text
    }
}
