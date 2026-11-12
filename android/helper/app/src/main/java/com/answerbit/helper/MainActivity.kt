package com.answerbit.helper

import android.app.Activity
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.os.StatFs
import android.util.Log
import android.view.View
import android.view.WindowInsets
import android.widget.Button
import android.widget.EditText
import android.widget.TextView
import org.json.JSONObject
import java.io.IOException
import java.net.SocketTimeoutException
import java.time.OffsetDateTime
import java.util.TimeZone
import java.util.UUID

class MainActivity : Activity() {

    private lateinit var config: HelperConfig
    private lateinit var api: HelperApi
    private lateinit var queue: FailureQueue
    private lateinit var statusText: TextView
    private lateinit var resultText: TextView
    private lateinit var serverInput: EditText
    private lateinit var deviceInput: EditText
    private lateinit var tokenInput: EditText
    private lateinit var queueText: TextView
    private lateinit var taskQuery: TextView
    private lateinit var taskPlatform: TextView
    private lateinit var taskProgress: TextView
    private lateinit var envStatus: TextView
    private lateinit var startButton: Button
    private lateinit var getTaskButton: Button
    private lateinit var checkEnvButton: Button
    private var currentAssignment: Assignment? = null
    private var jobPollCount = 0

    private val handler = Handler(Looper.getMainLooper())
    private val pollRunnable = object : Runnable {
        override fun run() {
            refreshTask(manual = false)
            handler.postDelayed(this, 4000)
        }
    }
    private var pendingAction: String? = null
    private var pendingNonce: String? = null
    private var pendingJobId: String = ""
    private var pendingPlatform: String = ""
    private var pendingSource: String = "clipboard"
    private var pendingExtraText: String? = null
    private var focusTimeout: Runnable? = null
    private var retrying = false
    private val foregroundHeartbeatGate = ForegroundHeartbeatGate()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        applySystemBarInsets()

        config = HelperConfig(this)
        api = HelperApi(config)
        queue = FailureQueue(this)

        statusText = findViewById(R.id.statusText)
        resultText = findViewById(R.id.resultText)
        serverInput = findViewById(R.id.serverInput)
        deviceInput = findViewById(R.id.deviceInput)
        tokenInput = findViewById(R.id.tokenInput)
        queueText = findViewById(R.id.queueText)
        taskQuery = findViewById(R.id.taskQuery)
        taskPlatform = findViewById(R.id.taskPlatform)
        taskProgress = findViewById(R.id.taskProgress)
        envStatus = findViewById(R.id.envStatus)
        startButton = findViewById(R.id.startButton)
        getTaskButton = findViewById(R.id.getTaskButton)
        checkEnvButton = findViewById(R.id.checkEnvButton)

        findViewById<Button>(R.id.saveButton).setOnClickListener { saveConfig() }
        findViewById<Button>(R.id.testButton).setOnClickListener { testConnection() }
        findViewById<Button>(R.id.captureButton).setOnClickListener {
            preparationForManualCapture()
            maybeRunPending()
        }
        findViewById<Button>(R.id.retryButton).setOnClickListener {
            retryQueue(manual = true)
        }
        getTaskButton.setOnClickListener { refreshTask(manual = true) }
        checkEnvButton.setOnClickListener { checkEnvironment() }
        startButton.setOnClickListener { startCollection() }
        startButton.isEnabled = false

        loadConfigToUi()
        updateQueueLabel()
        handleIntent(intent)
    }

    /** Android 15+ targetSdk 35 强制 edge-to-edge：把系统栏高度作为根布局 padding，
     *  让浅色背景垫在状态栏下方，深色状态栏图标才可读。 */
    private fun applySystemBarInsets() {
        val root = findViewById<View>(R.id.rootScroll)
        root.setOnApplyWindowInsetsListener { view, insets ->
            val top: Int
            val bottom: Int
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                val bars = insets.getInsets(
                    WindowInsets.Type.statusBars() or WindowInsets.Type.navigationBars()
                )
                top = bars.top
                bottom = bars.bottom
            } else {
                @Suppress("DEPRECATION")
                top = insets.systemWindowInsetTop
                @Suppress("DEPRECATION")
                bottom = insets.systemWindowInsetBottom
            }
            view.setPadding(view.paddingLeft, top, view.paddingRight, bottom)
            insets
        }
        root.requestApplyInsets()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        updateQueueLabel()
        if (config.hasToken() && config.deviceId.isNotBlank() &&
            config.serverBaseUrl.isNotBlank() &&
            foregroundHeartbeatGate.shouldSend(System.currentTimeMillis())
        ) {
            heartbeatAsync("foreground")
        }
        if (pendingAction == null) retryQueue(manual = false)
        if (config.hasToken()) {
            handler.removeCallbacks(pollRunnable)
            handler.postDelayed(pollRunnable, 800)
        }
    }

    override fun onPause() {
        handler.removeCallbacks(pollRunnable)
        super.onPause()
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) maybeRunPending()
    }

    override fun onDestroy() {
        focusTimeout?.let { handler.removeCallbacks(it) }
        handler.removeCallbacksAndMessages(null)
        super.onDestroy()
    }

    // ------------------------------------------------------------------
    // Intent 入口：CANARY / CAPTURE / ACTION_SEND
    // ------------------------------------------------------------------
    private fun handleIntent(intent: Intent?) {
        when (intent?.action) {
            ACTION_CANARY -> {
                pendingNonce = intent.getStringExtra("nonce")
                pendingJobId = intent.getStringExtra("job_id") ?: ""
                pendingPlatform = intent.getStringExtra("platform_code") ?: ""
                pendingExtraText = null
                preparePending(ACTION_CANARY)
            }
            ACTION_CAPTURE -> {
                pendingJobId = intent.getStringExtra("job_id") ?: ""
                pendingPlatform = intent.getStringExtra("platform_code") ?: ""
                pendingSource = intent.getStringExtra("source") ?: "clipboard"
                pendingExtraText = null
                preparePending(ACTION_CAPTURE)
            }
            Intent.ACTION_SEND -> {
                pendingJobId = intent.getStringExtra("job_id") ?: ""
                pendingPlatform = intent.getStringExtra("platform_code") ?: ""
                pendingSource = "share"
                pendingExtraText = intent.getStringExtra(Intent.EXTRA_TEXT)
                preparePending(ACTION_CAPTURE)
            }
            Intent.ACTION_VIEW -> {
                val uri = intent.data ?: return
                val path = uri.path ?: ""
                if (path.contains("helper-enroll") || uri.scheme == "answerbit") {
                    val code = uri.getQueryParameter("code") ?: ""
                    if (code.isNotBlank()) {
                        val server = uri.getQueryParameter("server")
                            ?: deriveServer(uri)
                        runEnrollment(code, server)
                    }
                }
            }
        }
    }

    private fun deriveServer(uri: Uri): String {
        if (uri.scheme == "answerbit") return config.serverBaseUrl
        val prefix = (uri.path ?: "").substringBefore("/app/helper-enroll")
        val port = if (uri.port > 0) ":${uri.port}" else ""
        return "${uri.scheme}://${uri.host}$port$prefix"
    }

    private fun runEnrollment(code: String, server: String) {
        showStatus("扫码绑定中…")
        Thread {
            try {
                val info = JSONObject().apply {
                    put("device_name", "${Build.MANUFACTURER} ${Build.MODEL}")
                    put("model", Build.MODEL)
                    put("android_version", Build.VERSION.RELEASE)
                    put("app_versions", installedApps())
                }
                val result = api.enroll(server, code, info)
                if (result.deviceId.isBlank() || result.deviceToken.isBlank()) {
                    runOnUiThread { showResult("E_ENROLL_EMPTY") }
                    return@Thread
                }
                config.save(result.serverBaseUrl, result.deviceId, result.deviceToken)
                runOnUiThread {
                    loadConfigToUi()
                    showStatus("绑定成功")
                    showResult(
                        "OK enrolled\nserver=${result.serverBaseUrl}\n" +
                            "device=${result.deviceId}"
                    )
                    refreshTask(manual = true)
                }
            } catch (exc: ApiException) {
                runOnUiThread {
                    showResult("E_ENROLL_${exc.code}\n${exc.body.take(300)}")
                }
            } catch (_: SocketTimeoutException) {
                runOnUiThread { showResult("E_ENROLL_TIMEOUT") }
            } catch (_: IOException) {
                runOnUiThread { showResult("E_ENROLL_NETWORK") }
            }
        }.start()
    }

    private fun preparationForManualCapture() {
        pendingJobId = ""
        pendingPlatform = ""
        pendingSource = "clipboard"
        pendingExtraText = null
        preparePending(ACTION_CAPTURE)
    }

    private fun preparePending(action: String) {
        pendingAction = action
        showStatus("等待前台焦点…")
        handler.post { maybeRunPending() }
        focusTimeout?.let { handler.removeCallbacks(it) }
        val timeout = Runnable {
            if (pendingAction != null) {
                val action = pendingAction
                pendingAction = null
                showResult("E_NO_FOCUS")
                Log.i(TAG, "CAPTURE_ABORT no_focus")
                heartbeatAsync(if (action == ACTION_CANARY) "canary" else "capture")
            }
        }
        focusTimeout = timeout
        handler.postDelayed(timeout, FOCUS_TIMEOUT_MS)
    }

    private fun maybeRunPending() {
        val action = pendingAction ?: return
        if (!hasWindowFocus()) return
        pendingAction = null
        focusTimeout?.let { handler.removeCallbacks(it) }
        when (action) {
            ACTION_CANARY -> runCanary()
            ACTION_CAPTURE -> runCapture(pendingExtraText)
        }
    }

    // ------------------------------------------------------------------
    // CANARY
    // ------------------------------------------------------------------
    private fun runCanary() {
        val nonce = pendingNonce?.trim().orEmpty()
        if (nonce.isEmpty()) {
            showResult("E_NONCE_MISSING")
            heartbeatAsync("canary")
            return
        }
        val clipboard = getSystemService(ClipboardManager::class.java)
        clipboard.setPrimaryClip(ClipData.newPlainText("answerbit-canary", nonce))
        val hash = Hashes.sha256Hex(nonce)
        config.setCanaryHash(pendingJobId, hash)
        showResult("canary 已写入\njob=${pendingJobId.ifBlank { "-" }}\nhash=${hash.take(12)}…")
        Log.i(TAG, "CANARY_OK job=${pendingJobId} hash=${hash.take(12)}")
        heartbeatAsync("canary")
    }

    // ------------------------------------------------------------------
    // CAPTURE
    // ------------------------------------------------------------------
    private fun runCapture(extraText: String?) {
        // 首次读取 URL 的时间；后续重试必须原样发送，不能被 OffsetDateTime.now() 覆盖。
        val capturedAt = OffsetDateTime.now().toString()
        val text = (extraText ?: readClipboard()).trim()
        if (text.isEmpty()) {
            finishCapture("E_CLIPBOARD_EMPTY")
            return
        }
        val storedCanary = config.canaryHash(pendingJobId)
        if (storedCanary.isNotEmpty() && Hashes.sha256Hex(text) == storedCanary) {
            finishCapture("E_CANARY_VALUE")
            return
        }

        val urls = ShareUrl.extractHttpsUrls(text)
        if (urls.isEmpty()) {
            finishCapture("E_URL_MISSING")
            return
        }
        val key = UUID.randomUUID().toString()
        val candidate = urls.first()
        var queuedJobId = pendingJobId
        var queuedPlatform = pendingPlatform

        showStatus("已读取剪贴板，查询 active job…")
        Thread {
            try {
                val job = api.getActiveJob()
                if (job == null) {
                    enqueue(key, "", candidate, pendingPlatform, "no_active_job", capturedAt)
                    showResult("E_QUEUED (orphan)\nno_active_job")
                    return@Thread
                }
                queuedJobId = job.jobId
                val platform = job.platformCode.ifBlank { pendingPlatform }
                queuedPlatform = platform
                if (pendingPlatform.isNotBlank() && platform.isNotBlank() &&
                    !pendingPlatform.equals(platform, ignoreCase = true)
                ) {
                    showResult("E_PLATFORM_MISMATCH\njob=$platform intent=$pendingPlatform")
                    return@Thread
                }
                val url = urls.firstOrNull { ShareUrl.isPublicShareUrl(it, platform) }
                if (url == null) {
                    showResult("E_PLATFORM_MISMATCH")
                    Log.i(TAG, "CAPTURE_REJECT platform=${platform}")
                    return@Thread
                }
                val result = api.postShareEvent(
                    jobId = job.jobId,
                    shareUrl = url,
                    source = pendingSource,
                    capturedAt = capturedAt,
                    idempotencyKey = key,
                    canaryHash = config.canaryHash(job.jobId),
                    platformCode = platform,
                )
                when (result.status) {
                    "accepted", "duplicate" -> {
                        queue.remove(key)
                        showResult(
                            "OK ${result.status}\nanswer_id=${result.answerId}\nevent=${result.eventId}"
                        )
                        Log.i(TAG, "CAPTURE_${result.status.uppercase()} answer=${result.answerId}")
                    }
                    "rejected" -> {
                        queue.remove(key)
                        showResult("E_REJECTED ${result.reason}")
                        Log.i(TAG, "CAPTURE_REJECTED reason=${result.reason}")
                    }
                    "retry_later" -> {
                        enqueue(key, job.jobId, url, platform,
                            "retry_later:${result.retryAfterSeconds}s", capturedAt)
                        showResult("E_QUEUED (retry_later ${result.retryAfterSeconds}s)")
                    }
                    "orphan" -> {
                        enqueue(key, "", url, platform, result.reason.ifBlank { "orphan" }, capturedAt)
                        showResult("E_QUEUED (orphan)\n${result.reason}")
                    }
                    "retryable", "in_progress" -> {
                        enqueue(key, job.jobId, url, platform, result.status, capturedAt)
                        showResult("E_QUEUED (${result.status})\n${result.reason}")
                    }
                    else -> {
                        enqueue(key, job.jobId, url, platform, result.status, capturedAt)
                        showResult("E_QUEUED (${result.status})")
                    }
                }
            } catch (exc: ApiException) {
                when {
                    exc.code == 401 -> showResult("E_AUTH")
                    exc.code == 0 -> showResult("E_CONFIG ${exc.body}")
                    else -> {
                        enqueue(key, queuedJobId, candidate, queuedPlatform,
                            "http_${exc.code}", capturedAt)
                        showResult("E_QUEUED (HTTP ${exc.code})")
                    }
                }
            } catch (_: SocketTimeoutException) {
                enqueue(key, queuedJobId, candidate, queuedPlatform, "timeout", capturedAt)
                showResult("E_TIMEOUT\n已加入本地重试队列")
            } catch (_: IOException) {
                enqueue(key, queuedJobId, candidate, queuedPlatform, "network", capturedAt)
                showResult("E_NETWORK\n已加入本地重试队列")
            } finally {
                heartbeatAsync("capture")
                runOnUiThread { updateQueueLabel() }
            }
        }.start()
    }

    private fun finishCapture(code: String) {
        showResult(code)
        Log.i(TAG, "CAPTURE_ABORT ${code}")
        heartbeatAsync("capture")
    }

    private fun enqueue(key: String, jobId: String, url: String, platform: String,
                        error: String, capturedAt: String) {
        queue.add(
            PendingEvent(
                idempotencyKey = key,
                jobId = jobId,
                shareUrl = url,
                platformCode = platform,
                source = pendingSource,
                canaryHash = config.canaryHash(jobId),
                capturedAt = capturedAt,
                queuedAt = OffsetDateTime.now().toString(),
                attempts = 0,
                lastError = error.take(200),
            )
        )
        runOnUiThread { updateQueueLabel() }
    }

    private fun retryQueue(manual: Boolean) {
        if (retrying) return
        if (config.deviceToken.isBlank()) return
        val candidates = queue.list().filter {
            manual || it.attempts < FailureQueue.MAX_AUTO_ATTEMPTS
        }
        if (candidates.isEmpty()) return
        retrying = true
        showStatus("正在重试 ${candidates.size} 条本地事件…")
        Thread {
            var stop = false
            for (event in candidates) {
                if (stop) break
                try {
                    var jobId = event.jobId
                    var platform = event.platformCode
                    if (jobId.isBlank()) {
                        val job = api.getActiveJob()
                        if (job == null) {
                            queue.setError(event.idempotencyKey, "no_active_job")
                            stop = true
                            continue
                        }
                        jobId = job.jobId
                        if (platform.isBlank()) platform = job.platformCode
                    }
                    if (!ShareUrl.isPublicShareUrl(event.shareUrl, platform)) {
                        queue.remove(event.idempotencyKey)
                        continue
                    }
                    val capturedAt = CapturedAtPolicy.resolve(
                        event.capturedAt, event.queuedAt,
                    ) {
                        Log.w(TAG, "QUEUE_LEGACY_MISSING_CAPTURED_AT key=${event.idempotencyKey}")
                        OffsetDateTime.now().toString()
                    }
                    val result = api.postShareEvent(
                        jobId = jobId,
                        shareUrl = event.shareUrl,
                        source = event.source,
                        capturedAt = capturedAt,
                        idempotencyKey = event.idempotencyKey,
                        canaryHash = event.canaryHash.ifBlank { config.canaryHash(jobId) },
                        platformCode = platform,
                    )
                    when (RetryPolicy.actionFor(result.status, result.reason)) {
                        QueueAction.REMOVE -> queue.remove(event.idempotencyKey)
                        QueueAction.KEEP_AND_INCREMENT ->
                            queue.incrementAttempt(event.idempotencyKey, result.status)
                        QueueAction.KEEP ->
                            queue.setError(event.idempotencyKey,
                                result.status + if (result.retryAfterSeconds > 0)
                                    ":${result.retryAfterSeconds}s" else "")
                    }
                } catch (exc: ApiException) {
                    queue.incrementAttempt(event.idempotencyKey, "http_${exc.code}")
                    if (exc.code == 401 || exc.code >= 500) stop = true
                } catch (_: IOException) {
                    queue.incrementAttempt(event.idempotencyKey, "network")
                    stop = true
                }
            }
            retrying = false
            runOnUiThread {
                updateQueueLabel()
                val left = queue.count()
                showStatus(
                    if (left > 0) "重试结束，仍有 ${left} 条待重试" else "重试完成"
                )
            }
        }.start()
    }

    // ------------------------------------------------------------------
    // 一键化任务 / 环境 / 开始采集
    // ------------------------------------------------------------------
    private fun refreshTask(manual: Boolean) {
        if (config.deviceToken.isBlank() || config.deviceId.isBlank()) {
            if (manual) showStatus("请先扫码绑定设备")
            return
        }
        if (manual) showStatus("获取采集任务…")
        Thread {
            try {
                val data = api.getAssignments()
                val pick = data.assignments.firstOrNull {
                    it.status in ("ready", "start_requested", "running")
                } ?: data.assignments.firstOrNull()
                currentAssignment = pick
                runOnUiThread { updateTaskUi(data, pick, manual) }
            } catch (exc: ApiException) {
                if (exc.code == 401) runOnUiThread { showResult("E_AUTH") }
                else if (manual) runOnUiThread { showResult("E_TASK_${exc.code}\n${exc.body.take(200)}") }
            } catch (_: IOException) {
                if (manual) runOnUiThread { showResult("E_NETWORK") }
            }
        }.start()
    }

    private fun updateTaskUi(data: AssignmentsResult, pick: Assignment?, manual: Boolean) {
        taskQuery.text = pick?.queryStr?.takeIf { it.isNotBlank() } ?: "当前无采集任务"
        taskPlatform.text = if (pick != null)
            "平台：${pick.platformName}（${pick.platformCode}）" else ""
        taskProgress.text = "批次进度：${data.completed} / ${data.total}"
        envStatus.text = when {
            data.envStatus.isBlank() -> "环境：待检查"
            data.ready -> "环境：${data.envStatus}"
            else -> "环境：${data.envStatus} · ${data.envReason}"
        }
        startButton.isEnabled = data.ready && pick != null && pick.status == "ready"
        startButton.text = when (pick?.status) {
            "start_requested" -> "已请求开始…"
            "running" -> "采集中…"
            "done" -> "已完成"
            "failed" -> "失败，请重新获取"
            else -> "开始采集"
        }
        if (manual) {
            showStatus(if (pick == null) "当前无采集任务" else "已获取任务")
            showResult(
                if (pick == null) "当前无采集任务"
                else "任务：${pick.queryStr}\n平台：${pick.platformName}\n" +
                    "状态：${pick.status}\n环境：${data.envStatus}\n" +
                    "批次：${data.completed}/${data.total}"
            )
        }
    }

    private fun checkEnvironment() {
        if (config.deviceToken.isBlank() || config.deviceId.isBlank()) {
            showStatus("请先扫码绑定设备")
            return
        }
        showStatus("检查环境中…")
        Thread {
            try {
                val payload = JSONObject().apply {
                    batteryPercent()?.let { put("battery", it) }
                    put("screen_on", isScreenOn())
                    put("apps", installedApps())
                    put("phone_network", hasNetwork())
                    put("phone_android_version", Build.VERSION.RELEASE)
                    put("phone_timezone", TimeZone.getDefault().id)
                    put("phone_storage_free_mb", freeStorageMb())
                    put("helper_version", HelperConfig.HELPER_VERSION)
                    put("log", "Helper 环境检查：${Build.MANUFACTURER} ${Build.MODEL} / " +
                        "Android ${Build.VERSION.RELEASE}")
                }
                val env = api.checkEnvironment(payload)
                runOnUiThread {
                    envStatus.text = if (env.ready) "环境：${env.status}"
                    else "环境：${env.status} · ${env.reason}"
                    showStatus("环境检查：${env.status}")
                    val lines = (env.logs.takeLast(6) + env.reason)
                        .filter { it.isNotBlank() }
                    showResult("环境：${env.status}\n" + lines.joinToString("\n"))
                    refreshTask(manual = false)
                }
            } catch (exc: ApiException) {
                runOnUiThread { showResult("E_ENV_${exc.code}\n${exc.body.take(200)}") }
            } catch (_: IOException) {
                runOnUiThread { showResult("E_ENV_NETWORK") }
            }
        }.start()
    }

    private fun startCollection() {
        val assignment = currentAssignment
        if (assignment == null) {
            showStatus("请先获取采集任务")
            return
        }
        startButton.isEnabled = false
        showStatus("已请求开始，等待 Host/Appium…")
        Thread {
            try {
                val state = api.startJob(assignment.jobId)
                runOnUiThread {
                    taskPlatform.text = "平台：${assignment.platformName} · $state"
                    showResult(
                        "OK start_requested\njob=${assignment.jobId}\n" +
                            "等待 Windows Host 自动执行"
                    )
                    pollJobStatus(assignment.jobId, 0)
                }
            } catch (exc: ApiException) {
                runOnUiThread {
                    showResult("E_START_${exc.code}\n${exc.body.take(200)}")
                    startButton.isEnabled = true
                }
            } catch (_: IOException) {
                runOnUiThread {
                    showResult("E_START_NETWORK")
                    startButton.isEnabled = true
                }
            }
        }.start()
    }

    private fun pollJobStatus(jobId: String, count: Int) {
        if (count > 60) return
        handler.postDelayed({
            Thread {
                try {
                    val status = api.getJobStatus(jobId)
                    val state = status.optString("state", "")
                    val error = status.optString("error_message", "")
                    runOnUiThread {
                        showStatus("任务状态：$state")
                        if (state == "running" || state == "start_requested") {
                            taskPlatform.text =
                                "${currentAssignment?.platformName ?: ""} · $state"
                            pollJobStatus(jobId, count + 1)
                        } else {
                            showResult("任务结束：$state\n$error")
                            refreshTask(manual = false)
                        }
                    }
                } catch (_: Exception) {
                    handler.postDelayed({ pollJobStatus(jobId, count + 1) }, 3000)
                }
            }.start()
        }, 2000)
    }

    private fun isScreenOn(): Boolean =
        getSystemService(PowerManager::class.java).isInteractive

    private fun hasNetwork(): Boolean {
        val cm = getSystemService(ConnectivityManager::class.java)
        val network = cm.activeNetwork ?: return false
        val caps = cm.getNetworkCapabilities(network) ?: return false
        return caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    private fun freeStorageMb(): Long {
        return try {
            val stat = StatFs(Environment.getDataDirectory().path)
            stat.availableBlocksLong * stat.blockSizeLong / (1024L * 1024L)
        } catch (_: Exception) {
            0L
        }
    }

    private fun installedApps(): JSONObject {
        val packages = mapOf(
            "deepseek" to "com.deepseek.chat",
            "doubao" to "com.larus.nova",
            "qwen" to "com.aliyun.tongyi",
            "kimi" to "com.moonshot.kimichat",
            "yuanbao" to "com.tencent.hunyuan.app.chat",
        )
        val out = JSONObject()
        val pm = packageManager
        for ((code, pkg) in packages) {
            val info = JSONObject().apply { put("package", pkg) }
            try {
                val pi = pm.getPackageInfo(pkg, 0)
                info.put("installed", true)
                info.put("version_name", pi.versionName ?: "")
                info.put("version_ok", true)
            } catch (_: PackageManager.NameNotFoundException) {
                info.put("installed", false)
            }
            out.put(code, info)
        }
        return out
    }

    // ------------------------------------------------------------------
    // 配置 / 连接测试
    // ------------------------------------------------------------------
    private fun saveConfig(): Boolean {
        val server = serverInput.text.toString().trim()
        if (!server.startsWith("http://", ignoreCase = true) &&
            !server.startsWith("https://", ignoreCase = true)
        ) {
            showResult("E_SERVER_URL")
            return false
        }
        val device = deviceInput.text.toString().trim()
        if (device.isEmpty()) {
            showResult("E_DEVICE_ID")
            return false
        }
        val token = tokenInput.text.toString().trim()
        if (token.isEmpty() && !config.hasToken()) {
            showResult("E_DEVICE_TOKEN")
            return false
        }
        config.save(server, device, token)
        tokenInput.setText("")
        loadConfigToUi()
        showStatus("配置已保存")
        return true
    }

    private fun loadConfigToUi() {
        serverInput.setText(config.serverBaseUrl)
        deviceInput.setText(config.deviceId)
        tokenInput.hint = if (config.hasToken()) "已保存 ${config.maskedToken()}" else "设备令牌"
    }

    private fun testConnection() {
        if (!saveConfig()) return
        showStatus("测试连接…")
        Thread {
            try {
                val job = api.getActiveJob()
                if (job == null) {
                    showStatus("连接成功（当前无活动 job）")
                } else {
                    showStatus("连接成功\njob=${job.jobId}\nplatform=${job.platformCode}")
                }
            } catch (exc: ApiException) {
                showStatus(if (exc.code == 401) "E_AUTH" else "连接失败 HTTP ${exc.code}")
            } catch (_: IOException) {
                showStatus("E_NETWORK")
            }
        }.start()
    }

    // ------------------------------------------------------------------
    // 工具
    // ------------------------------------------------------------------
    private fun readClipboard(): String {
        val clipboard = getSystemService(ClipboardManager::class.java)
        val clip = clipboard.primaryClip ?: return ""
        val parts = ArrayList<String>()
        for (i in 0 until clip.itemCount) {
            val item = clip.getItemAt(i)
            val value = item.text?.toString() ?: item.coerceToText(this)?.toString() ?: ""
            if (value.isNotBlank()) parts.add(value)
        }
        return parts.joinToString("\n").trim()
    }

    private fun heartbeatAsync(trigger: String) {
        val battery = batteryPercent()
        val screenOn = (getSystemService(PowerManager::class.java)).isInteractive
        Thread {
            try {
                api.heartbeat(trigger, battery, screenOn)
            } catch (_: Exception) {
                // 心跳失败不影响分享事件本身。
            }
        }.start()
    }

    private fun batteryPercent(): Int? {
        val manager = getSystemService(BatteryManager::class.java)
        val value = manager.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
        return if (value in 0..100) value else null
    }

    private fun updateQueueLabel() {
        queueText.text = getString(R.string.queue_label, queue.count())
    }

    private fun showStatus(message: String) {
        runOnUiThread {
            statusText.text = message
            val isError = message.contains("E_") ||
                message.contains("失败") || message.contains("错误")
            val isOk = message.startsWith("连接成功") ||
                message.startsWith("配置已保存") ||
                message.startsWith("重试完成") ||
                message.startsWith("canary 已写入")
            statusText.setBackgroundResource(
                when {
                    isError -> R.drawable.bg_pill_error
                    isOk -> R.drawable.bg_pill_ok
                    else -> R.drawable.bg_pill_neutral
                }
            )
            statusText.setTextColor(getColor(
                when {
                    isError -> R.color.error
                    isOk -> R.color.success
                    else -> R.color.text_primary
                }
            ))
            Log.i(TAG, "STATUS ${message.lineSequence().first()}")
        }
    }

    private fun showResult(message: String) {
        runOnUiThread {
            resultText.text = message
            val isError = (message.contains("E_") && !message.contains("E_QUEUED")) ||
                message.contains("REJECT") || message.contains("失败")
            val isOk = message.startsWith("OK ") || message.startsWith("canary 已写入")
            resultText.setBackgroundResource(
                when {
                    isError -> R.drawable.bg_result_error
                    isOk -> R.drawable.bg_result_ok
                    else -> R.drawable.bg_result
                }
            )
            resultText.setTextColor(getColor(
                when {
                    isError -> R.color.error
                    isOk -> R.color.success
                    else -> R.color.text_primary
                }
            ))
        }
    }

    companion object {
        const val ACTION_CANARY = "com.answerbit.helper.action.CANARY"
        const val ACTION_CAPTURE = "com.answerbit.helper.action.CAPTURE"
        private const val TAG = "AnswerBitHelper"
        private const val FOCUS_TIMEOUT_MS = 3_000L
    }
}
