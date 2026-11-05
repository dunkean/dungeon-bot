package fr.dungeonbot.protocol

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import okhttp3.Call
import okhttp3.Callback
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString.Companion.toByteString
import java.io.IOException
import java.net.URLDecoder
import java.net.URLEncoder
import java.util.concurrent.TimeUnit

/** Reaches the API like the page does: same cookies, same Origin, CSRF cookie copied to the header. */
class OkHttpTransport(
    private val origin: String,
    private val cookies: () -> String?,
    private val client: OkHttpClient = defaultClient(),
) : Transport {
    override fun fetchTicket(sessionId: String, deviceId: String, done: (TicketResult) -> Unit) {
        val body = buildJsonObject {
            put("purpose", "audio")
            put("device_id", deviceId)
        }.toString().toRequestBody("application/json".toMediaType())
        val builder = Request.Builder().url("$origin/api/v1/sessions/$sessionId/tickets").post(body)
            .header("Origin", origin)
        val cookie = cookies()
        if (cookie != null) {
            builder.header("Cookie", cookie)
            csrfOf(cookie)?.let { builder.header("X-CSRF-Token", it) }
        }
        client.newCall(builder.build()).enqueue(object : Callback {
            override fun onFailure(call: Call, e: IOException) = done(TicketResult.Failed(null, null))

            override fun onResponse(call: Call, response: Response) = response.use {
                done(parseTicket(it.code, it.isSuccessful, it.body?.string().orEmpty()))
            }
        })
    }

    override fun open(sessionId: String, ticket: String, events: SocketEvents): StreamSocket {
        val base = origin.replaceFirst("https://", "wss://").replaceFirst("http://", "ws://")
        val encoded = URLEncoder.encode(ticket, "UTF-8")
        val request = Request.Builder().url("$base/ws/v1/sessions/$sessionId/audio?ticket=$encoded")
            .header("Origin", origin).build()
        val socket = client.newWebSocket(request, object : WebSocketListener() {
            override fun onMessage(webSocket: WebSocket, text: String) = events.onText(text)

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                webSocket.close(1000, null)
                events.onClosed(code)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                events.onFailure(response?.code)
            }
        })
        return object : StreamSocket {
            override fun sendText(text: String) {
                socket.send(text)
            }

            override fun sendBinary(bytes: ByteArray) {
                socket.send(bytes.toByteString())
            }

            override fun queuedBytes() = socket.queueSize()

            override fun close(code: Int) {
                socket.close(code, null)
            }

            override fun cancel() = socket.cancel()
        }
    }

    companion object {
        /** The ping keeps NAT mappings alive; AudioStream's watchdog notices a dead path sooner. */
        fun defaultClient(): OkHttpClient = OkHttpClient.Builder()
            .pingInterval(10, TimeUnit.SECONDS)
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(15, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .build()

        fun csrfOf(cookieHeader: String): String? = cookieHeader.split(";")
            .map { it.trim() }
            .firstOrNull { it.startsWith("db_csrf=") }
            ?.removePrefix("db_csrf=")
            ?.let { URLDecoder.decode(it, "UTF-8") }

        internal fun parseTicket(status: Int, success: Boolean, body: String): TicketResult {
            val json = try {
                Json.parseToJsonElement(body).jsonObject
            } catch (_: Exception) {
                null
            }
            val ticket = json?.get("ticket")?.jsonPrimitive?.contentOrNull
            if (success && ticket != null) return TicketResult.Granted(ticket)
            return TicketResult.Failed(status, json?.get("detail")?.jsonPrimitive?.contentOrNull)
        }
    }
}
