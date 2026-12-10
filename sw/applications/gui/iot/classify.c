// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Distance (level 3) and inference (level 4): linear SVM over window ratios.
//
//   margin = BIAS + W_TONIC * tonic_ratio_milli + W_COAST * coast_ratio_milli
//
// The constants come from svm_model.h, generated from the trained model with
// the standardization folded into the weights and everything scaled by
// 2^IOT_SVM_SHIFT to integers, so no floating point is needed. Only the sign
// of the margin matters: positive = stress (1), otherwise not stress (0).
// The features are clamped to IOT_SVM_FEATURE_MAX_MILLI (1000x the previous
// mean, never reached by real signals) so the int64 sum cannot overflow.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 3

#include "classify.h"
#include "features.h"
#include "svm_model.h"
#include "div64.h"

iot_inference_t iot_inference;

static int64_t clamp_feature(uint32_t milli) {
    return (int64_t)(milli > IOT_SVM_FEATURE_MAX_MILLI ? IOT_SVM_FEATURE_MAX_MILLI : milli);
}

void iot_classify(void) {
    iot_inference.status = iot_features.status;
    if (iot_features.status != IOT_STATUS_VALID) {
        iot_inference.label = IOT_CLASS_NEGATIVE; // not transmitted
        return;
    }
    int64_t margin = IOT_SVM_BIAS
                   + (int64_t)IOT_SVM_W_TONIC * clamp_feature(iot_features.tonic_ratio_milli)
                   + (int64_t)IOT_SVM_W_COAST * clamp_feature(iot_features.coast_ratio_milli);
    iot_inference.label = margin > 0 ? IOT_CLASS_POSITIVE : IOT_CLASS_NEGATIVE;
    int64_t distance = IOT_SVM_DISTANCE_BIAS
                     + IOT_SVM_DISTANCE_W_TONIC * clamp_feature(iot_features.tonic_ratio_milli)
                     + IOT_SVM_DISTANCE_W_COAST * clamp_feature(iot_features.coast_ratio_milli);
    // Nano-units to thousandths, truncating toward zero. The input cap and
    // unit normal keep the result within int32 for this model.
    iot_inference.distance_milli = (int32_t)sdiv64_32(distance, 1000000);
}

#endif // IOT_PROCESSING_LEVEL >= 3
