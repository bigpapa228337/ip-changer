import java.io.File

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Версия приложения. Должна совпадать с APP_VERSION в common.py и тегом релиза.
val appVersionName = "3.0.0"
val appVersionCode = 30000

android {
    namespace = "ru.ipchanger.app"
    compileSdk = 35

    defaultConfig {
        applicationId = "ru.ipchanger.app"
        minSdk = 24
        targetSdk = 35
        versionCode = appVersionCode
        versionName = appVersionName
        // Репозиторий обновлений (owner/repo): -PupdateRepo=owner/repo или переменная окружения UPDATE_REPO.
        val repo = (project.findProperty("updateRepo") as String?)
            ?: System.getenv("UPDATE_REPO")
            ?: ""
        buildConfigField("String", "UPDATE_REPO", "\"${repo.trim()}\"")
        ndk {
            // libbox.aar содержит все 4 ABI; для телефонов достаточно arm64 и armeabi-v7a.
            abiFilters += listOf("arm64-v8a", "armeabi-v7a")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    signingConfigs {
        create("release") {
            val ks = System.getenv("ANDROID_KEYSTORE_PATH")
            if (!ks.isNullOrBlank() && File(ks).isFile) {
                storeFile = File(ks)
                storePassword = System.getenv("ANDROID_KEYSTORE_PASSWORD")
                keyAlias = System.getenv("ANDROID_KEY_ALIAS")
                keyPassword = System.getenv("ANDROID_KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            isShrinkResources = false
            val ks = System.getenv("ANDROID_KEYSTORE_PATH")
            signingConfig = if (!ks.isNullOrBlank() && File(ks).isFile) {
                signingConfigs.getByName("release")
            } else {
                // Без секретов CI собирает APK отладочным ключом (для обновлений поверх
                // предыдущей сборки он не подойдёт — задайте секреты репозитория).
                signingConfigs.getByName("debug")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
    kotlinOptions {
        jvmTarget = "17"
    }
    packaging {
        resources {
            excludes += setOf(
                "META-INF/DEPENDENCIES",
                "META-INF/LICENSE",
                "META-INF/LICENSE.txt",
                "META-INF/NOTICE",
                "META-INF/NOTICE.txt",
                "META-INF/*.kotlin_module",
            )
        }
    }
}

dependencies {
    implementation(files("libs/libbox.aar"))
    implementation("androidx.core:core:1.13.1")
}
