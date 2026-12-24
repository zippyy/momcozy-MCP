// Read-only device-specific probe for the owner's authenticated Momcozy
// Android development emulator. Use with the Frida CLI REPL.
// Configure only your own previously identified device and product IDs in a private local copy.
// No raw credentials are logged; only the private local output file contains
// the retrieved credentials. No camera settings, network requests, pairing,
// authentication, or permissions are changed.
'use strict';

const TARGET_ID = 'REPLACE_WITH_OWN_DEVICE_ID';
const PRODUCT_ID = 'REPLACE_WITH_OWN_PRODUCT_ID';
const OUTPUT = 'momcozy-lan-probe.json';

if (TARGET_ID.startsWith('REPLACE_') || PRODUCT_ID.startsWith('REPLACE_')) {
    throw new Error('Configure your own device and product IDs in a private local copy first.');
}

Java.perform(function () {
    const result = {
        device_id: TARGET_ID,
        product_id: PRODUCT_ID,
        local_key: null,
        p2p_password: null,
        p2p_id: null,
        uid: null
    };

    function str(v) {
        return v === null || v === undefined ? '' : String(v);
    }

    function status() {
        console.log('[BM04] local key: ' + (result.local_key ? 'FOUND' : 'pending') +
            ', P2P password: ' + (result.p2p_password ? 'FOUND' : 'pending') +
            ', SDK UID: ' + (result.uid ? 'FOUND' : 'pending'));
    }

    function save() {
        if (!result.local_key && !result.p2p_password) {
            status();
            return;
        }
        try {
            const app = Java.use('android.app.ActivityThread').currentApplication();
            if (!app) {
                console.log('[BM04] App context unavailable; file not written.');
                return;
            }
            const File = Java.use('java.io.File');
            const file = File.$new(app.getFilesDir(), OUTPUT);
            // If an earlier probe left a file, remove only our own output.
            // Java FileOutputStream truncates the file on open.
            const out = Java.use('java.io.FileOutputStream').$new(file, false);
            try {
                const bytes = Java.use('java.lang.String')
                    .$new(JSON.stringify(result)).getBytes('UTF-8');
                out.write.overload('[B').call(out, bytes);
                out.flush();
                out.getFD().sync();
            } finally {
                out.close();
            }
            file.setReadable(false, false);
            file.setWritable(false, false);
            file.setReadable(true, true);
            file.setWritable(true, true);
            status();
            console.log('[BM04] Private probe file updated.');
        } catch (_) {
            console.log('[BM04] Could not save private probe file.');
        }
    }

    function readDevice() {
        try {
            const home = Java.use('com.thingclips.smart.home.sdk.ThingHomeSdk');
            const data = home.getDataInstance();
            const bean = data ? data.getDeviceBean(TARGET_ID) : null;
            if (!bean) {
                console.log('[BM04] Device is not in the current SDK cache.');
            } else if (str(bean.getDevId()) !== TARGET_ID ||
                       str(bean.getProductId()) !== PRODUCT_ID) {
                console.log('[BM04] Device/product mismatch; no local key read.');
            } else {
                const key = str(bean.getLocalKey());
                if (key && key.length === 16) result.local_key = key;
            }
            const users = home.getUserInstance();
            const user = users ? users.getUser() : null;
            if (user) {
                const uid = str(user.getUid());
                if (uid) result.uid = uid;
            }
        } catch (_) {
            console.log('[BM04] SDK device or user accessor unavailable.');
        }
        save();
    }

    function capture(info, password) {
        try {
            // getId() is the same field assigned by setDevId() in this APK.
            if (str(info.getId()) !== TARGET_ID) return;
            const pw = str(password);
            if (!pw) return;
            const p2p = str(info.getP2pId());
            if (pw === result.p2p_password && p2p === result.p2p_id) return;
            result.p2p_password = pw;
            if (p2p) result.p2p_id = p2p;
            // Retry the local-key/UID read in case app initialization was earlier.
            readDevice();
        } catch (_) {
            console.log('[BM04] Camera accessor unavailable; no changes made.');
        }
    }

    readDevice();

    const cameraClass = 'com.thingclips.smart.camera.ipccamerasdk.bean.CameraInfoBean';
    try {
        const camera = Java.use(cameraClass);
        const original = camera.getPassword.overload();
        original.implementation = function () {
            const value = original.call(this);
            capture(this, value);
            return value;
        };
        console.log('[BM04] Camera accessor observer ready. Open the target camera.');
        // Try the existing objects too, in case the camera was already open.
        try {
            Java.choose(cameraClass, {
                onMatch: function (instance) {
                    if (str(instance.getId()) === TARGET_ID) {
                        capture(instance, original.call(instance));
                    }
                },
                onComplete: function () { status(); }
            });
        } catch (_) {
            console.log('[BM04] Existing objects unavailable; observing next live view.');
        }
    } catch (_) {
        console.log('[BM04] Camera observer could not be installed.');
    }
});
