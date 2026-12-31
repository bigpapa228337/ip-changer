package ru.ipchanger.app

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        instance = this
        try {
            Core.init(this)
        } catch (e: Throwable) {
            Core.lastError = e.message ?: e.toString()
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_STATUS, "IP Changer", NotificationManager.IMPORTANCE_LOW)
            )
            nm.createNotificationChannel(
                NotificationChannel(CHANNEL_UPDATE, "Обновления", NotificationManager.IMPORTANCE_DEFAULT)
            )
        }
    }

    companion object {
        lateinit var instance: App
        const val CHANNEL_STATUS = "ipchanger_status"
        const val CHANNEL_UPDATE = "ipchanger_update"
    }
}
