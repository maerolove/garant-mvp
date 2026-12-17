plugins {
    id("com.android.application")
}

android {
    namespace = "ru.garantplus.mvp"
    compileSdk = 34

    defaultConfig {
        applicationId = "ru.garantplus.mvp"
        minSdk = 24
        targetSdk = 34
        versionCode = 2
        versionName = "1.1"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
        }
        debug {
            isMinifyEnabled = false
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    packaging {
        resources {
            excludes += setOf("META-INF/*.kotlin_module", "META-INF/LICENSE*")
        }
    }
}
