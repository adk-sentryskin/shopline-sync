import { useAppBridge } from "../hooks/useAppBridge";
import { Redirect } from "@shoplinedev/appbridge";
import styles from "./index.module.css";
import { useTranslation } from "react-i18next";

export default () => {
  const app = useAppBridge();
  const { t } = useTranslation();

  const gotoHome = () => {
    const redirect = Redirect.create(app);
    redirect.routerTo("/");
  };

  return (
    <div>
      <div className={styles.title}>{t("welcome")}</div>
      <div>
        <p>
          {t("action.tip")}
          <button onClick={gotoHome}>{t("action.home")}</button>
        </p>
      </div>
    </div>
  );
};
