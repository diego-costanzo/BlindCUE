import QtQuick
import QtMultimedia
import QtQuick.Effects

Item {
    id: rootLayer
    required property int layerIndex
    required property var layerBridge

    objectName: "layerView" + layerIndex
    x: layerBridge.sliceX
    y: layerBridge.sliceY
    width: layerBridge.sliceW
    height: layerBridge.sliceH
    opacity: layerBridge.masterOpacity
    clip: true

    transform: Matrix4x4 {
        matrix: rootLayer.layerBridge.homographyMatrix
    }

    Image {
        id: surfMaskImg
        objectName: "surfaceMaskL" + rootLayer.layerIndex
        width: rootLayer.width
        height: rootLayer.height
        source: rootLayer.layerBridge.maskUrl
        visible: false
        cache: false
        asynchronous: false
        smooth: true
        layer.enabled: rootLayer.width > 0 && rootLayer.height > 0
            && rootLayer.layerBridge.maskEnabled
            && rootLayer.layerBridge.maskUrl !== ""
            && sceneBridge.isHardwareRhi
    }

    Item {
        id: layerContent
        objectName: "layerContentL" + rootLayer.layerIndex
        anchors.fill: parent
        layer.enabled: rootLayer.width > 0 && rootLayer.height > 0
            && rootLayer.layerBridge.maskEnabled
            && rootLayer.layerBridge.maskUrl !== ""
            && sceneBridge.isHardwareRhi
        layer.effect: MultiEffect {
            maskEnabled: true
            maskSource: surfMaskImg
        }

        VideoOutput {
            id: deck0Video
            objectName: "videoL" + rootLayer.layerIndex + "Deck0"
            x: rootLayer.layerBridge.mediaX
            y: rootLayer.layerBridge.mediaY
            width: rootLayer.layerBridge.mediaW
            height: rootLayer.layerBridge.mediaH
            z: rootLayer.layerBridge.deck0Z
            visible: rootLayer.layerBridge.videoVisible && rootLayer.layerBridge.deck0Visible
            opacity: rootLayer.layerBridge.deck0Opacity
            fillMode: rootLayer.layerBridge.videoStretch
                ? VideoOutput.Stretch
                : VideoOutput.PreserveAspectFit
            transform: Rotation {
                origin.x: rootLayer.layerBridge.rotOriginX
                origin.y: rootLayer.layerBridge.rotOriginY
                angle: rootLayer.layerBridge.rotationDeg
            }
        }

        VideoOutput {
            id: deck1Video
            objectName: "videoL" + rootLayer.layerIndex + "Deck1"
            x: rootLayer.layerBridge.mediaX
            y: rootLayer.layerBridge.mediaY
            width: rootLayer.layerBridge.mediaW
            height: rootLayer.layerBridge.mediaH
            z: rootLayer.layerBridge.deck1Z
            visible: rootLayer.layerBridge.videoVisible && rootLayer.layerBridge.deck1Visible
            opacity: rootLayer.layerBridge.deck1Opacity
            fillMode: rootLayer.layerBridge.videoStretch
                ? VideoOutput.Stretch
                : VideoOutput.PreserveAspectFit
            transform: Rotation {
                origin.x: rootLayer.layerBridge.rotOriginX
                origin.y: rootLayer.layerBridge.rotOriginY
                angle: rootLayer.layerBridge.rotationDeg
            }
        }

        Image {
            id: layerImage
            objectName: "imageL" + rootLayer.layerIndex
            x: rootLayer.layerBridge.mediaX
            y: rootLayer.layerBridge.mediaY
            width: rootLayer.layerBridge.mediaW
            height: rootLayer.layerBridge.mediaH
            z: 3
            visible: rootLayer.layerBridge.imageVisible && source !== ""
            opacity: rootLayer.layerBridge.imageOpacity
            source: rootLayer.layerBridge.imageUrl
            fillMode: Image.Stretch
            cache: false
            asynchronous: false
            smooth: true
            transform: Rotation {
                origin.x: rootLayer.layerBridge.rotOriginX
                origin.y: rootLayer.layerBridge.rotOriginY
                angle: rootLayer.layerBridge.rotationDeg
            }
        }
    }
}
