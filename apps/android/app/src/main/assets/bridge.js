// Runs at document start, only on the origin of the stored table link (see LobbyActivity).
(function () {
  if (window !== window.top || window.DungeonBotAndroid) return;
  var state = "{}";
  var port = function () {
    return window.DungeonBotAndroidPort;
  };
  var send = function (message) {
    var channel = port();
    if (channel) channel.postMessage(JSON.stringify(message));
  };
  var wire = function () {
    var channel = port();
    if (!channel) return false;
    channel.onmessage = function (event) {
      state = event.data;
      if (window.dungeonbotNativeMic) window.dungeonbotNativeMic(state);
    };
    send({ cmd: "hello" });
    return true;
  };
  if (!wire()) document.addEventListener("DOMContentLoaded", wire);

  window.DungeonBotAndroid = {
    startMic: function (sessionId, deviceId) {
      send({ cmd: "startMic", sessionId: sessionId, deviceId: deviceId });
    },
    stopMic: function () {
      send({ cmd: "stopMic" });
    },
    setMuted: function (muted) {
      send({ cmd: "setMuted", muted: !!muted });
    },
    getState: function () {
      return state;
    },
  };

  // Voiceprint takes and push-to-talk use getUserMedia. Native capture steps aside meanwhile,
  // because Android 8 and 9 refuse a second recorder and newer versions may silence one of the two.
  var media = navigator.mediaDevices;
  if (!media || !media.getUserMedia) return;
  var getUserMedia = media.getUserMedia.bind(media);
  var active = 0;
  var acquire = function () {
    if (active++ === 0) send({ cmd: "webCapture", active: true });
  };
  var release = function () {
    if (--active === 0) send({ cmd: "webCapture", active: false });
  };
  var nativeRunning = function () {
    try {
      return !!JSON.parse(state).running;
    } catch (error) {
      return false;
    }
  };
  var settle = function () {
    return new Promise(function (resolve) {
      setTimeout(resolve, nativeRunning() ? 200 : 0);
    });
  };
  send({ cmd: "webCapture", active: false }); // A reload loses any capture of the previous page.
  media.getUserMedia = function (constraints) {
    if (!constraints || !constraints.audio) return getUserMedia(constraints);
    acquire();
    return settle()
      .then(function () {
        return getUserMedia(constraints);
      })
      .then(
        function (stream) {
          var tracks = stream.getAudioTracks();
          var left = tracks.length;
          if (!left) release();
          tracks.forEach(function (track) {
            var done = false;
            var finish = function () {
              if (done) return;
              done = true;
              if (--left === 0) release();
            };
            var stop = track.stop.bind(track);
            track.stop = function () {
              stop();
              finish();
            };
            track.addEventListener("ended", finish);
          });
          return stream;
        },
        function (error) {
          release();
          throw error;
        },
      );
  };
})();
