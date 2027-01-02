import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from loguru import logger
from sklearn.metrics import (accuracy_score, precision_score, recall_score,
                             f1_score, confusion_matrix, classification_report,
                             roc_curve, auc, precision_recall_curve)

def evaluate_ml_model(model, X_test, y_test, predictions=None):
    """
    评估机器学习模型的性能

    参数:
        model: 训练好的模型
        X_test: 测试特征数据
        y_test: 测试标签数据
        predictions: 预测结果（如果为None则调用model.predict）

    返回:
        metrics_dict: 包含各种评估指标的字典
    """
    # 如果未提供预测结果，则使用模型进行预测
    if predictions is None:
        predictions = model.predict(X_test)

    # 计算基本指标
    accuracy = accuracy_score(y_test, predictions)

    # 多分类使用average参数
    precision = precision_score(y_test, predictions, average='weighted', zero_division=0)
    recall = recall_score(y_test, predictions, average='weighted', zero_division=0)
    f1 = f1_score(y_test, predictions, average='weighted', zero_division=0)

    # 计算混淆矩阵
    cm = confusion_matrix(y_test, predictions)

    # 归一化混淆矩阵
    _rowsum=cm.sum(axis=1,keepdims=True).astype(float)
    cm_normalized = np.where(_rowsum>0, cm.astype(float)/np.where(_rowsum>0,_rowsum,1), np.nan)

    # 保存基本指标到字典
    metrics_dict = {
        'accuracy': accuracy,
        'precision': precision,
        'recall': recall,
        'f1_score': f1,
        'confusion_matrix': cm,
        'confusion_matrix_normalized': cm_normalized
    }

    # 尝试计算类别概率（如果模型支持）
    try:
        # 对于三分类问题（-1, 0, 1）
        class_labels = np.unique(y_test)
        class_probs = model.predict_proba(X_test)

        # 保存ROC数据
        roc_data = {}
        for i, label in enumerate(model.classes_):
            if label == -1:  # 卖出信号
                fpr, tpr, _ = roc_curve(y_test == label, class_probs[:, i])
                roc_auc = auc(fpr, tpr)
                roc_data['sell'] = {'fpr': fpr, 'tpr': tpr, 'auc': roc_auc}
            elif label == 1:  # 买入信号
                fpr, tpr, _ = roc_curve(y_test == label, class_probs[:, i])
                roc_auc = auc(fpr, tpr)
                roc_data['buy'] = {'fpr': fpr, 'tpr': tpr, 'auc': roc_auc}

        metrics_dict['roc_data'] = roc_data
        metrics_dict['class_probs'] = class_probs
    except (AttributeError, ValueError) as e:
        logger.info(f"无法计算概率指标: {e}")

    # 打印分类报告
    logger.info("\n分类报告:")
    logger.info(f"{classification_report(y_test, predictions)}")

    # 打印主要指标
    logger.info(f"\n准确率: {accuracy:.4f}")
    logger.info(f"精确率: {precision:.4f}")
    logger.info(f"召回率: {recall:.4f}")
    logger.info(f"F1分数: {f1:.4f}")

    # 打印混淆矩阵
    logger.info("\n混淆矩阵:")
    logger.info(cm)

    # 返回指标字典
    return metrics_dict

def analyze_feature_importance(model, feature_names, top_n=20, plot_path=None):
    """
    分析特征重要性

    参数:
        model: 训练好的模型
        feature_names: 特征名称列表
        top_n: 显示前N个重要特征

    返回:
        feature_importance_df: 包含特征重要性的DataFrame
    """
    if isinstance(top_n,bool) or not isinstance(top_n,int) or top_n<=0:
        raise ValueError("top_n 须正整数")
    if hasattr(model, 'feature_importances_'):
        importances = np.asarray(model.feature_importances_,dtype=float)
    elif hasattr(model, 'coef_'):
        _coef=np.asarray(model.coef_,dtype=float)
        importances = np.mean(np.abs(_coef),axis=0) if _coef.ndim>1 else np.abs(_coef)
    else:
        logger.info("该模型不支持直接提取特征重要性")
        return None

    # 非有限重要性不得假排名:NaN 排序会冒充第一/末位,整批未评估拒绝
    if importances.ndim != 1 or len(importances) != len(feature_names):
        raise ValueError(
            f'特征重要性长度/维度与特征名不一致: {importances.shape} vs '
            f'{len(feature_names)}')
    if not np.all(np.isfinite(importances)):
        _bad = [str(feature_names[i]) for i in range(len(importances))
                if not np.isfinite(importances[i])]
        raise ValueError(f'特征重要性含非有限值未评估,拒绝排名: {_bad}')

    # 创建特征重要性DataFrame
    feature_importance = pd.DataFrame({
        'feature': feature_names,
        'importance': importances
    })

    # 按重要性排序
    feature_importance = feature_importance.sort_values(
        'importance', ascending=False)

    # 显示前N个特征
    top_features = feature_importance.head(top_n)

    logger.info(f"\n前{top_n}个重要特征:")
    for i, (index, row) in enumerate(top_features.iterrows()):
        logger.info(f"{i+1}. {row['feature']}: {row['importance']:.4f}")

    if plot_path:  # 绘图可选,不无条件写CWD覆盖同名文件
        plt.figure(figsize=(10, 8))
        plt.barh(top_features['feature'], top_features['importance'])
        plt.xlabel('重要性'); plt.ylabel('特征名称'); plt.title('特征重要性排名')
        plt.tight_layout(); plt.savefig(plot_path, dpi=300, bbox_inches='tight'); plt.close()

    return feature_importance
