/*
 * Copyright (C) 2006 The Android Open Source Project
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

package android.content.res;

import android.content.res.loader.ResourcesLoader;
import android.graphics.Movie;
import android.graphics.Typeface;
import android.graphics.drawable.Drawable;
import android.os.Bundle;
import android.util.AttributeSet;
import android.util.DisplayMetrics;
import android.util.TypedValue;

import org.xmlpull.v1.XmlPullParserException;

import java.io.IOException;
import java.io.InputStream;

/**
 * MangaList extension host: minimal AndroidCompat Resources providing valid DisplayMetrics
 * (matching KCEF's offscreen viewport) so View.getResources() and Context.getResources() do not
 * return null or throw Stub!.
 */
public class Resources {
    public static final int ID_NULL = 0;

    private static final Resources SYSTEM = new Resources(null, new DisplayMetrics(), null);

    private final AssetManager mAssets;
    private DisplayMetrics mMetrics;
    private Configuration mConfiguration;

    public Resources(AssetManager assets, DisplayMetrics metrics, Configuration config) {
        mAssets = assets;
        mMetrics = metrics != null ? metrics : new DisplayMetrics();
        mConfiguration = config;
    }

    public static Resources getSystem() {
        return SYSTEM;
    }

    public CharSequence getText(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Typeface getFont(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public CharSequence getQuantityText(int id, int quantity) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public String getString(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public String getString(int id, Object... formatArgs) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public String getQuantityString(int id, int quantity, Object... formatArgs) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public String getQuantityString(int id, int quantity) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public CharSequence getText(int id, CharSequence def) {
        return def;
    }

    public CharSequence[] getTextArray(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public String[] getStringArray(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int[] getIntArray(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public TypedArray obtainTypedArray(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public float getDimension(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int getDimensionPixelOffset(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int getDimensionPixelSize(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public float getFraction(int id, int base, int pbase) {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Drawable getDrawable(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Drawable getDrawable(int id, Theme theme) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Drawable getDrawableForDensity(int id, int density) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Drawable getDrawableForDensity(int id, int density, Theme theme) {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public Movie getMovie(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int getColor(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int getColor(int id, Theme theme) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public ColorStateList getColorStateList(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public ColorStateList getColorStateList(int id, Theme theme) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public boolean getBoolean(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public int getInteger(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public float getFloat(int id) {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public XmlResourceParser getLayout(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public XmlResourceParser getAnimation(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public XmlResourceParser getXml(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public InputStream openRawResource(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public InputStream openRawResource(int id, TypedValue value) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public AssetFileDescriptor openRawResourceFd(int id) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public void getValue(int id, TypedValue outValue, boolean resolveRefs) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public void getValueForDensity(int id, int density, TypedValue outValue, boolean resolveRefs) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(id));
    }

    public void getValue(String name, TypedValue outValue, boolean resolveRefs) throws NotFoundException {
        throw new NotFoundException("Resource " + name);
    }

    public static int getAttributeSetSourceResId(AttributeSet set) {
        return ID_NULL;
    }

    public final Theme newTheme() {
        return new Theme();
    }

    public TypedArray obtainAttributes(AttributeSet set, int[] attrs) {
        throw new RuntimeException("Stub!");
    }

    public void updateConfiguration(Configuration config, DisplayMetrics metrics) {
        if (config != null) {
            mConfiguration = config;
        }
        if (metrics != null) {
            mMetrics = metrics;
        }
    }

    public DisplayMetrics getDisplayMetrics() {
        return mMetrics;
    }

    public Configuration getConfiguration() {
        return mConfiguration;
    }

    public int getIdentifier(String name, String defType, String defPackage) {
        return ID_NULL;
    }

    public String getResourceName(int resid) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(resid));
    }

    public String getResourcePackageName(int resid) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(resid));
    }

    public String getResourceTypeName(int resid) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(resid));
    }

    public String getResourceEntryName(int resid) throws NotFoundException {
        throw new NotFoundException("Resource ID #0x" + Integer.toHexString(resid));
    }

    public void parseBundleExtras(XmlResourceParser parser, Bundle outBundle)
            throws XmlPullParserException, IOException {
        throw new RuntimeException("Stub!");
    }

    public void parseBundleExtra(String tagName, AttributeSet attrs, Bundle outBundle)
            throws XmlPullParserException {
        throw new RuntimeException("Stub!");
    }

    public final AssetManager getAssets() {
        return mAssets;
    }

    public final void flushLayoutCache() {
    }

    public final void finishPreloading() {
    }

    public void addLoaders(ResourcesLoader... loaders) {
    }

    public void removeLoaders(ResourcesLoader... loaders) {
    }

    public final class Theme {
        public void applyStyle(int resId, boolean force) {
        }

        public void setTo(Theme other) {
        }

        public TypedArray obtainStyledAttributes(int[] attrs) {
            throw new RuntimeException("Stub!");
        }

        public TypedArray obtainStyledAttributes(int resid, int[] attrs) throws NotFoundException {
            throw new RuntimeException("Stub!");
        }

        public TypedArray obtainStyledAttributes(AttributeSet set, int[] attrs, int defStyleAttr, int defStyleRes) {
            throw new RuntimeException("Stub!");
        }

        public boolean resolveAttribute(int resid, TypedValue outValue, boolean resolveRefs) {
            return false;
        }

        public Resources getResources() {
            return Resources.this;
        }

        public Drawable getDrawable(int id) throws NotFoundException {
            return Resources.this.getDrawable(id, this);
        }

        public int getChangingConfigurations() {
            return 0;
        }

        public void dump(int priority, String tag, String prefix) {
        }

        public void rebase() {
        }

        public int getExplicitStyle(AttributeSet set) {
            return ID_NULL;
        }

        public int[] getAttributeResolutionStack(int defStyleAttr, int defStyleRes, int explicitStyleRes) {
            return new int[0];
        }
    }

    public static class NotFoundException extends RuntimeException {
        public NotFoundException() {
        }

        public NotFoundException(String name) {
            super(name);
        }

        public NotFoundException(String name, Exception cause) {
            super(name, cause);
        }
    }
}
