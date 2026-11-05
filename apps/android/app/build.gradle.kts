import java.util.Properties

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
}

// Release signing lives outside the repository. See README.md to create it.
val keystoreProps = Properties().apply {
    val path = (project.findProperty("keystoreProps") as String?)
        ?: "${System.getProperty("user.home")}/.dungeonbot/android-keystore.properties"
    val file = File(path)
    if (file.isFile) file.inputStream().use { load(it) }
}

// The only site a deep link may open without asking. Pasted links work for any HTTPS site.
val deepLinkHost = (project.findProperty("deepLinkHost") as String?) ?: "dungeonbot.example.org"

android {
    namespace = "fr.dungeonbot.android"
    compileSdk = 35

    defaultConfig {
        applicationId = "fr.dungeonbot.android"
        minSdk = 26
        targetSdk = 35
        versionCode = 1
        versionName = "0.1.0"
        manifestPlaceholders["deepLinkHost"] = deepLinkHost
        buildConfigField("String", "TRUSTED_ORIGIN", "\"https://$deepLinkHost\"")
    }

    signingConfigs {
        if (keystoreProps.containsKey("storeFile")) {
            create("release") {
                storeFile = File(keystoreProps.getProperty("storeFile"))
                storePassword = keystoreProps.getProperty("storePassword")
                keyAlias = keystoreProps.getProperty("keyAlias")
                keyPassword = keystoreProps.getProperty("keyPassword")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = false
            signingConfig = signingConfigs.findByName("release")
        }
    }

    buildFeatures {
        buildConfig = true
    }

    testOptions {
        unitTests.isIncludeAndroidResources = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }
}

kotlin {
    jvmToolchain(17)
}

dependencies {
    implementation(project(":protocol"))
    implementation("androidx.core:core-ktx:1.15.0")
    implementation("androidx.webkit:webkit:1.12.1")
    testImplementation("org.robolectric:robolectric:4.14.1")
    testImplementation("androidx.test:core:1.6.1")
    testImplementation("org.jetbrains.kotlin:kotlin-test-junit:2.2.21")
}

// The site serves the app at /app/dungeonbot.apk: vite copies public/ into its build.
val publishApk by tasks.registering(Copy::class) {
    from(layout.buildDirectory.file("outputs/apk/release/app-release.apk"))
    into(rootProject.layout.projectDirectory.dir("../web/public/app"))
    rename { "dungeonbot.apk" }
}
afterEvaluate {
    tasks.named("assembleRelease") { finalizedBy(publishApk) }
}
