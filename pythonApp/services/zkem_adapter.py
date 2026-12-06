
# adapters/zkem_adapter.py
import base64
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from win32com.client import VARIANT


import pythoncom
import win32com.client

from services.adapters import DeviceAdapter
from services.common import zk_sdk_lock, tcp_reachable
from services.zkem_errors import zkem_last_error


class ZkemAdapter(DeviceAdapter):
    """
    Implémentation stand-alone (zkemkeeper.dll)
    — handle non utilisé, mais conservé pour compatibilité.
    """

    def __init__(self, machine):
        super().__init__(machine)  # crée self.handle = None
        self.ip, self.port = machine.addresseip, int(machine.port)
        self.com_key = getattr(machine, "comKey", None) or 0
        self.mn = 1  # n° machine interne
        self.zk = win32com.client.Dispatch("zkemkeeper.ZKEM")
        self.connected = False  # indicateur interne
        self.command_session_generation = 0

    # ------------------------------------------------------------
    # Connexion / déconnexion
    # ------------------------------------------------------------

    def connect(self, max_attempts: int = 3) -> bool:
        with zk_sdk_lock:
            # Appliquer le comKey (communication password) si défini sur la machine
            com_key = getattr(self.machine, 'comKey', 0) or 0
            if com_key:
                try:
                    self.zk.SetCommPassword(com_key)
                    logging.info("🔑 ComKey appliqué pour %s", self.ip)
                except Exception as e:
                    logging.warning("⚠️ SetCommPassword failed for %s: %s", self.ip, e)

            if self.com_key:
                try:
                    self.zk.SetCommPassword(int(self.com_key))
                except Exception as ex:
                    logging.warning("⚠️ SetCommPassword impossible pour %s : %s", self.ip, ex)

            for n in range(1, max_attempts + 1):
                try:
                    if self.zk.Connect_Net(self.ip, self.port):
                        self.connected = True
                        self.last_error = ""
                        logging.info("✅ ZKEM connecté %s", self.ip)
                        return True
                except Exception as e:
                    logging.warning("⚠️ Connect_Net exception %s:%s : %s", self.ip, self.port, e)

                self.connected = False
                err_code = zkem_last_error(self.zk)
                self.last_error = f"Connect_Net {self.ip}:{self.port} : code SDK {err_code}"
                try:
                    self.zk.Disconnect()
                except Exception:
                    pass

                logging.warning("ZKEM retry %s/%s (%s:%s) err=%s",
                                n, max_attempts, self.ip, self.port, err_code)
                time.sleep(0.5)

            return False

    def disconnect(self):
        with zk_sdk_lock:
            if self.connected:
                try:
                    self.zk.Disconnect()
                finally:
                    self.connected = False
                logging.info("🔌 ZKEM déconnecté %s", self.ip)

    def _ensure_conn(fn):
        def wrapper(self, *a, **kw):
            # Sonde TCP AVANT de prendre le verrou. Une machine éteinte est un
            # cas normal en salle : sans ce filtre, Connect_Net partirait sur
            # ses 3 tentatives (timeout SDK) en retenant zk_sdk_lock, gelant les
            # monitors de toutes les autres machines pour une seule absente.
            if not tcp_reachable(self.ip, self.port):
                raise ConnectionError(
                    f"ZKEM {self.ip}:{self.port} injoignable (TCP)"
                )

            with zk_sdk_lock:
                try:
                    if not self.connect():
                        raise ConnectionError(self.last_error)
                    return fn(self, *a, **kw)
                finally:
                    try:
                        self.disconnect()
                    except Exception:
                        logging.exception("Fermeture de la session de commande ZKEM impossible (%s)", self.ip)
                    # Une session de commande peut invalider l'abonnement RT
                    # même si le port de la borne reste joignable.
                    self.command_session_generation += 1

        return wrapper

    @_ensure_conn
    def add_user(self, pin, name, card_no, start_time, end_time) -> bool:
        """Programme un accès daté avant d'activer la fiche utilisateur."""
        try:
            start = datetime.strptime(start_time, "%Y%m%d")
            end = datetime.strptime(end_time, "%Y%m%d")
            if end < start:
                raise ValueError("la date de fin précède la date de début")
        except (TypeError, ValueError) as exc:
            logging.error("Dates de validité invalides pour le PIN %s : %s", pin, exc)
            return False

        pin = str(pin)
        if not self.zk.EnableDevice(self.mn, False):
            logging.error("EnableDevice(False) a échoué, code SDK %s", zkem_last_error(self.zk))
            return False

        try:
            if card_no and not self.zk.SetStrCardNumber(str(card_no)):
                logging.error("SetStrCardNumber a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False

            if not self.zk.SSR_SetUserInfo(self.mn, pin, name, "", 0, False):
                logging.error("SSR_SetUserInfo a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False

            if not self.zk.SetUserValidDate(
                self.mn, pin, 1, 1,
                start.strftime("%Y-%m-%d 00:00:00"),
                end.strftime("%Y-%m-%d 23:59:59"),
            ):
                logging.error("SetUserValidDate a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False

            if not self.zk.RefreshData(self.mn):
                logging.error("RefreshData a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False

            if not self.zk.SSR_EnableUser(self.mn, pin, True):
                logging.error("SSR_EnableUser a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False

            if not self.zk.RefreshData(self.mn):
                logging.error("RefreshData après activation a échoué pour le PIN %s, code SDK %s",
                              pin, zkem_last_error(self.zk))
                return False
        finally:
            if not self.zk.EnableDevice(self.mn, True):
                raise RuntimeError(
                    f"Réactivation de la borne impossible, code SDK {zkem_last_error(self.zk)}"
                )

        return True

    @_ensure_conn  # réutilise le décorateur existant
    def upload_user_photo(self, pin: str, photo_path: str) -> bool:
        """
        Envoie la photo faciale (JPG) à CETTE machine, afin que le
        terminal crée automatiquement le template visage de l’utilisateur.

        :param pin:        badge/pin utilisateur
        :param photo_path: chemin complet du fichier JPG (peut être mal nommé)
        :return:           True si l’upload a réussi, False sinon
        """
        # 1) Vérifications préalables --------------------------------------
        if not os.path.isfile(photo_path):
            logging.error("❌ Fichier introuvable : %s", photo_path)
            return False

        correct_name = f"verify_biophoto_9_{pin}.jpg"
        temp_dir = os.path.dirname(photo_path)
        correct_path = os.path.join(temp_dir, correct_name)

        # 2) Renomme si besoin (la machine exige ce nom) --------------------
        try:
            if photo_path != correct_path:
                os.replace(photo_path, correct_path)
                logging.info("📸 Photo renommée ➜ %s", correct_path)
        except Exception as ex:
            logging.error("❌ Impossible de renommer la photo : %s", ex)
            return False

        # 3) Envoi à la machine via zkemkeeper -----------------------------
        try:
            self.zk.EnableDevice(self.mn, False)
            success = self.zk.SendUserFacePhoto(self.mn, correct_path)
            if success:
                logging.info("✅ FaceID envoyé pour PIN %s (%s)", pin, self.ip)
            else:
                logging.error("❌ SendUserFacePhoto KO (PIN %s) err=%s",
                              pin, zkem_last_error(self.zk))
        except Exception as ex:
            logging.warning("⚠️ Exception SendUserFacePhoto : %s", ex)
            success = False
        finally:
            # On réactive le lecteur dans tous les cas
            try:
                self.zk.RefreshData(self.mn)
                self.zk.EnableDevice(self.mn, True)
            except Exception:
                pass

        return bool(success)

    def resource_path(self,relative_path: str, subfolder: str = None) -> str:
        if getattr(sys, 'frozen', False):
            base_dir = os.path.dirname(sys.executable)
        else:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            base_dir = os.path.dirname(base_dir)
        if subfolder:
            base_dir = os.path.join(base_dir, subfolder)

        return os.path.join(base_dir, relative_path)

    @_ensure_conn
    def download_user_photo(self, pin: str, path: str) -> bool:
        """
        Télécharge la photo/empreinte faciale (JPG) via l’utilitaire C#
        « ConsoleApp1.exe » qui appelle GetUserFacePhotoByName.

        :param pin:      code utilisateur
        :param path:     chemin complet où copier la photo finale (…\\<pin>.jpg)
        :return:         True si OK, False sinon
        """
        base_path = Path(self.resource_path("", subfolder="getuserfacephoto"))
        exe_path= base_path / "ConsoleApp1.exe"

        if not exe_path.exists():
            logging.error("❌ ConsoleApp1.exe introuvable : %s", exe_path)
            return False

        # dossier temporaire où ConsoleApp1 place le fichier
        temp_dir = Path(path).parent
        temp_dir.mkdir(parents=True, exist_ok=True)

        cmd = [
            str(exe_path),
            self.machine.addresseip,          # IP
            str(self.machine.port),           # port
            str(pin),                         # user PIN
            str(temp_dir)                     # dossier destination
        ]

        logging.info("📡 [FACE] Lancement exe : %s", " ".join(cmd))
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=30
            )
            logging.debug("STDOUT: %s", res.stdout.strip())
            logging.debug("STDERR: %s", res.stderr.strip())

            if res.returncode != 0:
                logging.error("❌ ConsoleApp1 a retourné %s", res.returncode)
                return False

            # le .exe sauve le fichier sous <pin>.jpg dans temp_dir
            src_file = temp_dir / f"verify_biophoto_9_{pin}.jpg"
            dest_file = Path(path)

            if not src_file.exists():
                logging.error("❌ Fichier JPG non créé : %s", src_file)
                return False

            # copie / écrase si déjà présent
            src_file.replace(dest_file)
            logging.info("✅ Photo visage téléchargée ➜ %s", dest_file)
            return True

        except subprocess.TimeoutExpired:
            logging.error("⏳ ConsoleApp1.exe a dépassé 30 s")
            return False
        except Exception as ex:
            logging.exception("⚠️ Exception download_face : %s", ex)
            return False

    def _extract_template_from_com_result(self, res):
        """
        res peut être:
        - bool
        - tuple: (success, template, length) ou (success, flag, template, length) ...
        On extrait la string template de façon robuste.
        """
        if res is None:
            return None

        if isinstance(res, tuple) and len(res) >= 2:
            success = bool(res[0])
            if not success:
                return None

            # le template est généralement le seul "str" du tuple
            for item in res[1:]:
                if isinstance(item, str) and item.strip():
                    return item.strip()
            return None

        # si jamais le COM renvoie juste True/False
        if isinstance(res, bool):
            return None

        return None

    def _read_template_str(self, user_id: str, finger_id: int):
        """
        Tente SSR_GetUserTmpStr puis GetUserTmpExStr avec plusieurs signatures possibles.
        Retourne template base64 ou None.
        """
        # 1) SSR_GetUserTmpStr (souvent dispo)
        if hasattr(self.zk, "SSR_GetUserTmpStr"):
            m = getattr(self.zk, "SSR_GetUserTmpStr")
            variants = [
                (int(self.mn), str(user_id), int(finger_id)),
                (int(self.mn), str(user_id), int(finger_id), "", 0),
            ]
            for args in variants:
                try:
                    res = m(*args)
                    tpl = self._extract_template_from_com_result(res)
                    if tpl:
                        return tpl
                except TypeError:
                    continue
                except Exception as e:
                    logging.debug(f"SSR_GetUserTmpStr fail args={args}: {e}")

        # 2) GetUserTmpExStr (souvent dispo si SetUserTmpExStr existe)
        if hasattr(self.zk, "GetUserTmpExStr"):
            m = getattr(self.zk, "GetUserTmpExStr")
            variants = [
                (int(self.mn), int(user_id), int(finger_id)),
                (int(self.mn), int(user_id), int(finger_id), 0, "", 0),
            ]
            for args in variants:
                try:
                    res = m(*args)
                    tpl = self._extract_template_from_com_result(res)
                    if tpl:
                        return tpl
                except TypeError:
                    continue
                except Exception as e:
                    logging.debug(f"GetUserTmpExStr fail args={args}: {e}")

        return None

    @_ensure_conn
    def get_fingerprints(self, pin: str) -> list[dict]:
        """
        Standalone SDK : on teste FingerID 0..9.
        """
        pin_str = str(pin)
        out = []

        for fid in range(0, 10):
            tpl = self._read_template_str(pin_str, fid)
            if tpl:
                out.append({
                    "fingerId": fid,
                    "template": tpl,     # base64 (compatible avec SetUserTmpExStr)
                    "source": "STANDALONE"
                })

        return out

    @_ensure_conn
    def delete_user(self, pin, finger_id=None) -> bool:
        """Supprime l'utilisateur (empreintes incluses)"""
        return self.zk.SSR_DeleteEnrollData(self.mn, pin, 1)

    def authorize_user(self, pin) -> bool:
        """L'activation est déjà effectuée par add_user."""
        return True

    @_ensure_conn
    def unauthorize_user(self, pin) -> bool:
        """Désactive la fiche et retire sa période d'accès sur la borne."""
        pin = str(pin)
        expired_start = "2020-01-01 00:00:00"
        expired_end = "2020-01-02 23:59:59"

        disabled = self.zk.SSR_EnableUser(self.mn, pin, False)
        if not disabled:
            logging.error("SSR_EnableUser(False) a échoué pour le PIN %s, code SDK %s",
                          pin, zkem_last_error(self.zk))
        expired = self.zk.SetUserValidDate(self.mn, pin, 1, 1, expired_start, expired_end)
        if not expired:
            logging.error("SetUserValidDate a échoué pour le PIN %s, code SDK %s",
                          pin, zkem_last_error(self.zk))
        refreshed = self.zk.RefreshData(self.mn)
        if not refreshed:
            logging.error("RefreshData après retrait d'accès a échoué pour le PIN %s, code SDK %s",
                          pin, zkem_last_error(self.zk))
        if not (disabled and expired and refreshed):
            return False

        user_info = self.zk.SSR_GetUserInfo(self.mn, pin)
        valid_date = self.zk.GetUserValidDate(self.mn, pin)
        try:
            expiry_confirmed = (valid_date[0] and valid_date[1] == 1
                                and datetime.strptime(valid_date[4], "%Y-%m-%d %H:%M:%S")
                                <= datetime.strptime(expired_end, "%Y-%m-%d %H:%M:%S"))
            if user_info[0] and not user_info[4] and expiry_confirmed:
                return True
        except (IndexError, TypeError, ValueError):
            pass
        logging.error("Retrait du PIN %s non confirmé par la relecture ZKEM", pin)
        return False

    @staticmethod
    def bytes_to_long_array(template_bytes) -> list[int]:

        """
        Convert fingerprint bytes into list of 32-bit unsigned integers for SetEnrollData.
        Each int is 4 bytes in little-endian order.
        """
        # Make sure it's plain bytes
        if not isinstance(template_bytes, (bytes, bytearray)):
            template_bytes = bytes(template_bytes)

        # Pad to multiple of 4
        pad_len = (4 - len(template_bytes) % 4) % 4
        template_bytes += b'\x00' * pad_len

        longs = []
        for i in range(0, len(template_bytes), 4):
            val = int.from_bytes(template_bytes[i:i + 4], byteorder='little', signed=False)
            longs.append(val)

        return longs

    @_ensure_conn
    def add_fingerprint(self, user_id: str, fingerprint_template: bytes, finger_id: int) -> bool:
        """
        Add a fingerprint template to the ZK device for a specific user.

        Args:
            user_id: User PIN/ID (string, e.g. "1001")
            fingerprint_template: Captured fingerprint template (bytes, ZK format)
            finger_id: Finger ID (0-9, where 0=Thumb)
        """
        if not self.zk:
            logging.error(" ZK device not connected")
            return False

        try:
            name, password, privilege, enabled = "", "", 0, True
            exists = self.zk.SSR_GetUserInfo(self.mn, str(user_id), name, password, privilege, enabled)
            if not exists[0]:
                logging.info(f" User {user_id} does not exist, creating...")
                ok = self.zk.SSR_SetUserInfo(self.mn, str(user_id), f"User{user_id}", "", 0, True)
                if not ok:
                    logging.error(f"Failed to create user {user_id}")
                    return False
            if hasattr(fingerprint_template, 'tobytes'):
                fingerprint_bytes = fingerprint_template.tobytes()
            elif hasattr(fingerprint_template, 'data'):
                fingerprint_bytes = fingerprint_template.data
            else:
                fingerprint_bytes = bytes(fingerprint_template)

            fingerprint_template_base64 = base64.b64encode(fingerprint_bytes).decode('utf-8')

            success = self.zk.SetUserTmpExStr(
                int(self.mn),  # LONG dwMachineNumber
                int(user_id),  # LONG dwEnrollNumber
                int(finger_id),  # LONG dwFingerIndex
                int(1),  # LONG Flag
                fingerprint_template_base64  # BSTR TmpData
            )

            if success:
                logging.info(f"Fingerprint added successfully for User={user_id}, FingerID={finger_id}")
                return True
            else:
                logging.error(f"Failed to add fingerprint for User={user_id}, FingerID={finger_id} (err={zkem_last_error(self.zk)})")
                return False

        except Exception as e:
            logging.exception(f"Exception in add_fingerprint for User={user_id}: {e}")
            return False

    @_ensure_conn
    def delete_fingerprint(self, pin: str, finger_id: int) -> bool:
        """
        Delete a specific fingerprint template from the ZK device.

        Args:
            pin: User PIN/ID (string, e.g. "1001")
            finger_id: Finger ID to delete (0-9, where 0=Thumb)

        Returns:
            True if fingerprint was deleted successfully, False otherwise
        """
        if not self.zk:
            logging.error("❌ ZK device not connected")
            return False

        try:
            self.zk.EnableDevice(self.mn, False)
            success = self.zk.SSR_DeleteEnrollDataExt(
                self.mn,  # Machine number
                str(pin),  # User PIN
                int(finger_id)  # Finger ID (0-9)
            )

            if success:
                logging.info(f"Fingerprint deleted for PIN={pin}, FingerID={finger_id}")

            return True

        except Exception as e:
            logging.exception(f"Exception in delete_fingerprint for PIN={pin}, FingerID={finger_id}: {e}")
            return False

        finally:
            try:
                self.zk.RefreshData(self.mn)
                self.zk.EnableDevice(self.mn, True)
            except Exception:
                pass

    @_ensure_conn
    def open_door(self, duration_seconds: float = 5.0) -> bool:
        """
        Ouvre la porte (relais) du terminal standalone.

        :param duration_seconds: durée d'ouverture en secondes
        """
        try:
            delay = int(max(1, duration_seconds) * 10)  # doc : Delay/10 = secondes
            ok = self.zk.ACUnlock(self.mn, delay)
            if not ok:
                err = zkem_last_error(self.zk)
                logging.error("❌ ACUnlock KO %s err=%s", self.ip, err)
                return False

            logging.info("✅ Porte ouverte sur standalone %s pendant %ss", self.ip, duration_seconds)
            return True

        except Exception as exc:
            logging.exception("❌ Exception ACUnlock sur %s : %s", self.ip, exc)
            return False
