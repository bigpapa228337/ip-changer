package ru.ipchanger.app

import org.json.JSONArray
import org.json.JSONObject

/** Сборка JSON-конфига sing-box для TUN-режима на Android (аналог build_tun_config в subcore.py). */
object SingBoxConfig {
    fun buildTunConfig(node: Node): String {
        val proxy = JSONObject(node.outbound.toString())
        proxy.put("tag", "proxy")

        val root = JSONObject()
        root.put("log", JSONObject().put("level", "warn").put("timestamp", false))

        val dns = JSONObject()
        val servers = JSONArray()
        servers.put(
            JSONObject().put("type", "https").put("tag", "dns-remote")
                .put("server", "1.1.1.1").put("detour", "proxy")
        )
        servers.put(JSONObject().put("type", "udp").put("tag", "dns-direct").put("server", "1.1.1.1"))
        dns.put("servers", servers)
        dns.put("final", "dns-remote")
        root.put("dns", dns)

        val tun = JSONObject()
            .put("type", "tun")
            .put("tag", "tun-in")
            .put("address", JSONArray().put("172.19.0.1/30").put("fdfe:dcba:9876::1/126"))
            .put("mtu", 1400)
            .put("auto_route", true)
            .put("strict_route", true)
            .put("stack", "mixed")
        root.put("inbounds", JSONArray().put(tun))

        val outbounds = JSONArray()
        outbounds.put(proxy)
        outbounds.put(JSONObject().put("type", "direct").put("tag", "direct"))
        root.put("outbounds", outbounds)

        val rules = JSONArray()
        rules.put(JSONObject().put("action", "sniff"))
        rules.put(JSONObject().put("protocol", "dns").put("action", "hijack-dns"))
        rules.put(JSONObject().put("ip_is_private", true).put("outbound", "direct"))
        val route = JSONObject()
            .put("rules", rules)
            .put("final", "proxy")
            .put("auto_detect_interface", true)
            .put("default_domain_resolver", "dns-direct")
        root.put("route", route)
        return root.toString()
    }
}
