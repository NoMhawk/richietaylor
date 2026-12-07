// Settings for the plane tracker. Edit these, not app.js.
window.PLANE_CONFIG = {
  registration: "G-SVAN",
  hex: "407986",                 // ICAO Mode S code for G-SVAN

  // After changing any plane file, bump the ?v= number in index.html so phones load the new version.
  // Where the page gets live data. The public feeds don't allow web pages
  // to read them directly, so this points at a small relay (see relay/README.md).
  // "{hex}" is replaced with the code above. Leave empty until the relay is set up.
  relayUrl: "https://plane-relay.cloudfare-f06.workers.dev",

  airfield: { name: "Dunkeswell", lat: 50.8597, lon: -3.2342, elevationFt: 840 },

  pollSeconds: 5,                // how often to check for a new position
  lostAfterSeconds: 60,          // no position for this long = out of range
  jumpAltitudeFt: 15000,         // typical full-altitude exit, used for the gauge and ETA
  exitMinAltitudeFt: 3000,       // descents starting above this count as "jumpers away"
  canopyMinutes: [5, 8]          // rough time from exit to landing, for the landing estimate
};
