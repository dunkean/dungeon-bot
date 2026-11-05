plugins {
    id("org.jetbrains.kotlin.jvm")
}

kotlin {
    jvmToolchain(17)
}

dependencies {
    api("com.squareup.okhttp3:okhttp:4.12.0")
    implementation("org.jetbrains.kotlinx:kotlinx-serialization-json:1.7.3")
    testImplementation("org.jetbrains.kotlin:kotlin-test-junit:2.2.21")
}

tasks.test {
    useJUnit()
    testLogging {
        events("passed", "skipped", "failed")
        showStandardStreams = true
    }
    // Live test against a local demo API, see LiveApiTest. Skipped unless this property is given.
    val live = project.findProperty("liveApi") as String?
    if (live != null) {
        systemProperty("dungeonbot.liveApi", live)
        outputs.upToDateWhen { false }
    }
}
