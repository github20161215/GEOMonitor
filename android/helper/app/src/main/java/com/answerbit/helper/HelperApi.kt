package com.answerbit.helper

import org.json.JSONObject
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.time.OffsetDateTime

class ApiException(val code: Int, val body: String) : IOException("HTTP $code")

data class ActiveJob(
    val jobId: String,
    val batchId: String,
    val promptId: String,
    val platformCode: String,
    val leaseUntil: String,
    val queryStr: String = "",
    val platformName: String = "",
    val batchCompleted: Int = 0,
    val batchTotal: Int = 0,
    val readinessStatus: String = "",
    val readinessReady: Boolean = false,
    val readinessReason: String = "",
)

data class Assignment(
    val jobId: String,
    val batchId: String,
    val promptId: String,
    val queryStr: String,
    val platformCode: String,
    val platformName: String,
    val collectUrl: String,
    val leaseUntil: String,
    val status: String,
    val errorCode: String = "",
    val errorMessage: String = "",
)

data class AssignmentsResult(
    val assignments: List<Assignment>,
    val completed: Int,
    val total: Int,
    val envStatus: String,
    val ready: Boolean,
    val envReason: String,
    val finished: Boolean,
    val success: Int,
    val failed: Int,
    val skipped: Int,
    val pending: Int,
    val summaryTotal: Int,
)

data class EnvironmentResult(
    val status: String,
    val ready: Boolean,
    val reason: String,
    val checks: JSONObject,
    val logs: List<String>,
)

data class EnrollResult(
    val serverBaseUrl: String,
    val deviceId: String,
    val deviceToken: String,
    val deviceName: String,
)

data class ShareResult(
    val httpCode: Int,
    val status: String,
    val eventId: String,
    val answerId: String,
    val reason: String,
    val processed: Boolean,
    val retryAfterSeconds: Int,
)

class HelperApi(private val config: HelperConfig) {

    fun getActiveJob(): ActiveJob? {
        val response = request("GET", jobUrl(), null, 15_000)
        if (response.code == 204) return null
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        val obj = JSONObject(response.body)
        val progress = obj.optJSONObject("batch_progress") ?: JSONObject()
        val readiness = obj.optJSONObject("readiness") ?: JSONObject()
        return ActiveJob(
            jobId = obj.optString("job_id", ""),
            batchId = obj.optString("batch_id", ""),
            promptId = obj.optString("prompt_id", ""),
            platformCode = obj.optString("platform_code", ""),
            leaseUntil = obj.optString("lease_until", ""),
            queryStr = obj.optString("query_str", ""),
            platformName = obj.optString("platform_name", ""),
            batchCompleted = progress.optInt("completed", 0),
            batchTotal = progress.optInt("total", 0),
            readinessStatus = readiness.optString("status", ""),
            readinessReady = readiness.optBoolean("ready", false),
            readinessReason = readiness.optString("reason", ""),
        )
    }

    /** 扫码兑换：不需要设备 token；返回一次性 device_token。 */
    fun enroll(serverBaseUrl: String, code: String,
               deviceInfo: JSONObject): EnrollResult {
        val body = JSONObject(deviceInfo.toString()).apply {
            put("enrollment_code", code)
            put("helper_version", HelperConfig.HELPER_VERSION)
        }
        val url = ShareUrl.apiUrl(serverBaseUrl, "/enroll")
        val response = requestRaw("POST", url, body.toString(), 30_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        val obj = JSONObject(response.body)
        return EnrollResult(
            serverBaseUrl = obj.optString("server_base_url", serverBaseUrl),
            deviceId = obj.optString("device_id", ""),
            deviceToken = obj.optString("device_token", ""),
            deviceName = obj.optString("device_name", ""),
        )
    }

    /** 用采集链接里的 share token 生成一次性绑定码（公开接口，不需要设备 token）。 */
    fun createEnrollmentCode(serverBaseUrl: String, shareToken: String): String {
        val base = ShareUrl.normalizeBaseUrl(serverBaseUrl)
        val url = "$base/api/collect-share/${pathSegment(shareToken)}/android/enrollment-code"
        val response = requestRaw("POST", url, "{}", 20_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        return JSONObject(response.body).optString("enrollment_url", "")
    }

    fun getAssignments(): AssignmentsResult {
        val response = request(
            "GET", apiUrl("/devices/${pathSegment(config.deviceId)}/assignments"),
            null, 20_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        val obj = JSONObject(response.body)
        val progress = obj.optJSONObject("batch_progress") ?: JSONObject()
        val summary = obj.optJSONObject("summary") ?: JSONObject()
        val device = obj.optJSONObject("device") ?: JSONObject()
        val arr = obj.optJSONArray("assignments") ?: org.json.JSONArray()
        val out = ArrayList<Assignment>()
        for (i in 0 until arr.length()) {
            val a = arr.optJSONObject(i) ?: continue
            out.add(Assignment(
                jobId = a.optString("job_id", ""),
                batchId = a.optString("batch_id", ""),
                promptId = a.optString("prompt_id", ""),
                queryStr = a.optString("query_str", ""),
                platformCode = a.optString("platform_code", ""),
                platformName = a.optString("platform_name", ""),
                collectUrl = a.optString("collect_url", ""),
                leaseUntil = a.optString("lease_until", ""),
                status = a.optString("status", ""),
                errorCode = a.optString("error_code", ""),
                errorMessage = a.optString("error_message", ""),
            ))
        }
        return AssignmentsResult(
            assignments = out,
            completed = progress.optInt("completed", 0),
            total = progress.optInt("total", 0),
            envStatus = device.optString("status", ""),
            ready = device.optBoolean("ready", false),
            envReason = device.optString("reason", ""),
            finished = obj.optBoolean("finished", false),
            success = summary.optInt("success", 0),
            failed = summary.optInt("failed", 0),
            skipped = summary.optInt("skipped", 0),
            pending = summary.optInt("pending", 0),
            summaryTotal = summary.optInt("total", 0),
        )
    }

    fun getEnvironment(platformCode: String = ""): EnvironmentResult {
        val suffix = if (platformCode.isBlank()) ""
        else "?platform_code=${URLEncoder.encode(platformCode, "UTF-8")}"
        val response = request(
            "GET", apiUrl("/devices/${pathSegment(config.deviceId)}/environment$suffix"),
            null, 20_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        return parseEnvironment(JSONObject(response.body))
    }

    fun checkEnvironment(payload: JSONObject): EnvironmentResult {
        val response = request(
            "POST", apiUrl("/devices/${pathSegment(config.deviceId)}/environment/check"),
            payload.toString(), 30_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        return parseEnvironment(JSONObject(response.body))
    }

    fun startJob(jobId: String): String {
        val body = JSONObject().put("device_id", config.deviceId)
        val response = request(
            "POST", apiUrl("/jobs/${pathSegment(jobId)}/start"),
            body.toString(), 20_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        return JSONObject(response.body).optString("state", "start_requested")
    }

    fun getJobStatus(jobId: String): JSONObject {
        val response = request(
            "GET", apiUrl("/jobs/${pathSegment(jobId)}/status"
                + "?device_id=${URLEncoder.encode(config.deviceId, "UTF-8")}"),
            null, 20_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        return JSONObject(response.body)
    }

    private fun parseEnvironment(obj: JSONObject): EnvironmentResult {
        val checks = obj.optJSONObject("checks") ?: JSONObject()
        val logsArr = obj.optJSONArray("logs") ?: org.json.JSONArray()
        val logs = ArrayList<String>()
        for (i in 0 until logsArr.length()) logs.add(logsArr.optString(i, ""))
        return EnvironmentResult(
            status = obj.optString("status", ""),
            ready = obj.optBoolean("ready", false),
            reason = obj.optString("reason", ""),
            checks = checks,
            logs = logs,
        )
    }

    fun postShareEvent(
        jobId: String,
        shareUrl: String,
        source: String,
        capturedAt: String,
        idempotencyKey: String,
        canaryHash: String,
        platformCode: String,
    ): ShareResult {
        val body = JSONObject().apply {
            put("device_id", config.deviceId)
            put("job_id", jobId)
            put("share_url", shareUrl)
            put("source", source)
            put("captured_at", capturedAt)
            put("idempotency_key", idempotencyKey)
            put("helper_version", HelperConfig.HELPER_VERSION)
            put("canary_hash", canaryHash)
            put("platform_code", platformCode)
        }
        val response = request("POST", apiUrl("/share-events"), body.toString(), 60_000)
        if (response.code !in 200..299) throw ApiException(response.code, response.body)
        val obj = try {
            JSONObject(response.body)
        } catch (_: Exception) {
            JSONObject()
        }
        return ShareResult(
            httpCode = response.code,
            status = obj.optString("status", if (response.code == 202) "in_progress" else "error"),
            eventId = obj.optString("event_id", ""),
            answerId = obj.optString("answer_id", ""),
            reason = obj.optString("reason", ""),
            processed = obj.optBoolean("processed", false),
            retryAfterSeconds = obj.optInt("retry_after_seconds", 0),
        )
    }

    fun heartbeat(trigger: String, batteryPercent: Int?, screenOn: Boolean?) {
        val body = JSONObject().apply {
            put("helper_version", HelperConfig.HELPER_VERSION)
            if (batteryPercent != null) put("battery", batteryPercent)
            if (screenOn != null) put("screen_on", screenOn)
            put("trigger", trigger)
            put("captured_at", OffsetDateTime.now().toString())
        }
        request("POST", apiUrl("/devices/${pathSegment(config.deviceId)}/helper-heartbeat"),
            body.toString(), 15_000)
    }

    private fun apiUrl(path: String): String =
        ShareUrl.apiUrl(config.serverBaseUrl, path)

    private fun jobUrl(): String =
        apiUrl("/devices/${pathSegment(config.deviceId)}/active-job")

    private fun pathSegment(value: String): String =
        URLEncoder.encode(value, "UTF-8").replace("+", "%20")

    private data class Response(val code: Int, val body: String)

    private fun request(
        method: String,
        url: String,
        body: String?,
        readTimeoutMs: Int,
    ): Response = requestRaw(method, url, body, readTimeoutMs, requireAuth = true)

    private fun requestRaw(
        method: String,
        url: String,
        body: String?,
        readTimeoutMs: Int,
        requireAuth: Boolean = false,
    ): Response {
        if (requireAuth) {
            if (config.deviceId.isBlank()) throw ApiException(0, "missing_device_id")
            if (config.deviceToken.isBlank()) throw ApiException(401, "missing_device_token")
            if (config.serverBaseUrl.isBlank()) throw ApiException(0, "missing_server_url")
        }
        val token = if (requireAuth) config.deviceToken else ""

        val connection = (URL(url).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            connectTimeout = 10_000
            readTimeout = readTimeoutMs
            if (token.isNotBlank()) setRequestProperty("Authorization", "Bearer $token")
            setRequestProperty("Accept", "application/json")
            useCaches = false
        }
        try {
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8")
                connection.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = connection.responseCode
            val stream = if (code in 200..299) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() } ?: ""
            return Response(code, text)
        } finally {
            connection.disconnect()
        }
    }
}
