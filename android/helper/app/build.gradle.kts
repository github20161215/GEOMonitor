plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.answerbit.helper"
    compileSdk = 35

    defaultConfig {
        applicationId = "com.answerbit.helper"
        minSdk = 26
        targetSdk = 35
        versionCode = 10
        versionName = "0.2.8"
    }

    // 发布签名只从环境变量读取，密钥/口令不进仓库。
    // 未配置时 assembleRelease 仍可产出 unsigned APK 供验收，但不能直接分发给用户。
    signingConfigs {
        val keystore = System.getenv("ANSWERBIT_HELPER_KEYSTORE").orEmpty()
        if (keystore.isNotBlank()) {
            create("release") {
                storeFile = file(keystore)
                storePassword = System.getenv("ANSWERBIT_HELPER_STORE_PASSWORD")
                keyAlias = System.getenv("ANSWERBIT_HELPER_KEY_ALIAS")
                keyPassword = System.getenv("ANSWERBIT_HELPER_KEY_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfigs.findByName("release")?.let { signingConfig = it }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = "17"
    }
}

dependencies {
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    implementation("com.journeyapps:zxing-android-embedded:4.3.0")
    // zxing-android-embedded 的 CaptureManager 直接使用 ContextCompat，
    // 但 AAR 未把 androidx 依赖带进来，必须显式声明，否则扫码页一打开就崩溃。
    implementation("androidx.appcompat:appcompat:1.7.0")
}
