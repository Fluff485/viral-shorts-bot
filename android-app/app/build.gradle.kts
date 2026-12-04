plugins {
    id("com.android.application")
}

val syncWebAssets by tasks.registering(Copy::class) {
    from(rootProject.projectDir.resolve("../src/gta6_shorts/dashboard_ui"))
    into(layout.projectDirectory.dir("src/main/assets/web"))
}

tasks.named("preBuild") {
    dependsOn(syncWebAssets)
}

android {
    namespace = "com.viralshorts.dashboard"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.viralshorts.dashboard"
        minSdk = 26
        targetSdk = 36
        versionCode = 3
        versionName = "2.0.0"
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            // Signed with debug keystore out-of-the-box so the APK installs directly on Android devices
            signingConfig = signingConfigs.getByName("debug")
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}
