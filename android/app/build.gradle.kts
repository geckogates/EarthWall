import java.text.SimpleDateFormat
import java.util.Date
import org.jetbrains.kotlin.gradle.dsl.JvmTarget

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

android {
    namespace = "com.geckogates.earthwall"
    compileSdk = 36
    defaultConfig {
        applicationId = "com.geckogates.earthwall"
        minSdk = 33
        targetSdk = 35
        versionCode = (System.currentTimeMillis() / 60_000).toInt()      // every build is newer than the last
        versionName = SimpleDateFormat("yyyy.MM.dd-HHmm").format(Date())
    }
    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            // Whoever builds it signs it with the key of their own PC. An
            // update has to carry the same one.
            signingConfig = signingConfigs.getByName("debug")
        }
    }
    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin { compilerOptions { jvmTarget.set(JvmTarget.JVM_17) } }
