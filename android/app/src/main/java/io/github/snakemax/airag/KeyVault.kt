package io.github.snakemax.airag

import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/**
 * Encrypts AIRAG's saved API keys (airag/keyvault.py) with an AES-256 key that lives in the Android Keystore.
 * The key never leaves the Keystore (secure hardware where the phone has it), so the encrypted values only work
 * on this phone, inside AIRAG. Called from Python only; not reachable from the web page.
 * Values in and out are base64; open() returns "" when a value can't be unlocked.
 */
object KeyVault {
    private const val ALIAS = "airag-settings-keys"
    private const val IV_BYTES = 12
    private const val TAG_BITS = 128
    private val lock = Any()

    private fun key(): SecretKey = synchronized(lock) {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (ks.getKey(ALIAS, null) as? SecretKey)?.let { return it }
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        gen.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
        )
        gen.generateKey()
    }

    @JvmStatic
    fun seal(plainB64: String): String {
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.ENCRYPT_MODE, key())                       // the Keystore picks a fresh random IV
        val ct = c.doFinal(Base64.decode(plainB64, Base64.NO_WRAP))
        return Base64.encodeToString(c.iv + ct, Base64.NO_WRAP)
    }

    @JvmStatic
    fun open(sealedB64: String): String = try {
        val all = Base64.decode(sealedB64, Base64.NO_WRAP)
        val c = Cipher.getInstance("AES/GCM/NoPadding")
        c.init(Cipher.DECRYPT_MODE, key(), GCMParameterSpec(TAG_BITS, all.copyOfRange(0, IV_BYTES)))
        Base64.encodeToString(c.doFinal(all.copyOfRange(IV_BYTES, all.size)), Base64.NO_WRAP)
    } catch (e: Exception) {
        ""
    }
}
