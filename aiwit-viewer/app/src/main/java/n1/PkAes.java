package n1;

import java.nio.charset.StandardCharsets;

import javax.crypto.Cipher;
import javax.crypto.spec.IvParameterSpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * AES-128-CBC decryption matching ciapp's FUN_00050a48 and the vendor
 * decryptAESData JNI routine.
 *
 * The camera keeps a fixed 16-byte key buffer: an 8-character pk is stored
 * followed by eight zero bytes.  libEZMediaUtils reads the key from a Java
 * string pointer instead, so for 8-character pks it reads past the string and
 * decryption becomes unreliable.  This helper builds the 16-byte buffer
 * explicitly, uses it as both key and IV, and copies only the plaintext length
 * carried in RTP header bytes 8..11 (little endian).
 */
public final class PkAes {
    private PkAes() {
    }

    public static byte[] decrypt(byte[] data, String pk, int plainLen) {
        if (data == null || data.length == 0 || pk == null || pk.isEmpty()) {
            return null;
        }
        try {
            byte[] key = new byte[16];
            byte[] raw = pk.getBytes(StandardCharsets.UTF_8);
            System.arraycopy(raw, 0, key, 0, Math.min(raw.length, key.length));

            int blocks = ((data.length + 15) / 16) * 16;
            byte[] input = data;
            if (blocks != data.length) {
                input = new byte[blocks];
                System.arraycopy(data, 0, input, 0, data.length);
            }

            Cipher cipher = Cipher.getInstance("AES/CBC/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE,
                    new SecretKeySpec(key, "AES"),
                    new IvParameterSpec(key));
            byte[] out = cipher.doFinal(input);

            int len = plainLen > 0 && plainLen <= out.length ? plainLen : out.length;
            byte[] trimmed = new byte[len];
            System.arraycopy(out, 0, trimmed, 0, len);
            return trimmed;
        } catch (Exception e) {
            e.printStackTrace();
            return null;
        }
    }
}
